"""In-memory storage backend.

Implements the StorageBackend protocol using plain dictionaries.
Supports multiple named graphs via a dict-of-dicts pattern.
Vector search uses brute-force cosine similarity; lexical search scores the
corpus on every call (`storage/bm25.py`) rather than maintaining an index.
"""

import copy
import math
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Literal, TypeVar

from pydantic import BaseModel

from epimemer.core.seat import JudgeConfirmation
from epimemer.core.temporal import merged_validity
from epimemer.core.types import (
    Agent,
    DecisionKind,
    DecisionRecord,
    EdgeType,
    EmbeddingRecord,
    EpistemicNode,
    Fact,
    Inference,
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
    Topic,
    migration_disposition,
    node_judge_ids,
    recorded_relation_label,
    standing_relation_pairs,
    was_active_at,
    with_retirement,
    with_return,
)
from epimemer.storage.active_graph import GraphGuard, make_graph_guard
from epimemer.storage.bm25 import bm25_scores, containment_first
from epimemer.storage.protocol import (
    MAX_COUNTER,
    DeferralOverrides,
    EdgeDirection,
    MergeOverrides,
    PassagesCited,
    ReflectAttempt,
    ReflectCompletion,
    WarningOverrides,
    completed_reflect_attempt,
    next_timeline_version,
    normalize_for_storage,
    require_own_passages,
    validate_counter,
    validate_graph_name,
)

_M = TypeVar("_M", bound=BaseModel)


def _copy[M: BaseModel](model: _M) -> _M:
    """Deep-copy a record crossing the storage boundary.

    The store must not share object identity with its callers in either
    direction: a caller mutating a returned record would otherwise rewrite the
    store with no write call, and mutating an object after storing it would
    change what was stored. A serializing backend cannot behave that way, so
    aliasing here would let code pass in-memory that is broken in production.
    """
    return model.model_copy(deep=True)


def _store[M: BaseModel](model: _M) -> _M:
    """Prepare a record for the store: normalized, then detached from the caller.

    Writes go through here rather than `_copy` so this backend applies the same
    None-dropping every backend does. Without it the in-memory store would be
    *more* faithful than a serializing one, and a caller that wrote
    `metadata={"note": None}` would read it back here and lose it in production
    — exactly the kind of divergence that lets broken code pass its tests.
    """
    return _copy(normalize_for_storage(model))


def _utc_instant(at: datetime) -> datetime:
    """Normalize a datetime to UTC for ordering; naive datetimes are treated as UTC."""
    return at.replace(tzinfo=UTC) if at.tzinfo is None else at.astimezone(UTC)


def _copy_all[M: BaseModel](models: Iterable[_M]) -> list[_M]:
    return [m.model_copy(deep=True) for m in models]


def _put_timeline(graph: _GraphStore, timeline: Timeline) -> None:
    """Store `timeline` on the version check every backend applies.

    Compared against the stored object rather than anything the caller holds,
    and raised before the dict is touched, so a refused write changes nothing.
    """
    stored = graph.timelines.get(timeline.id)
    version = next_timeline_version(timeline, None if stored is None else stored.version)
    graph.timelines[timeline.id] = _store(timeline.model_copy(update={"version": version}))


def _cosine_similarity(a: list[float], b: list[float]) -> float:
    dot = sum(x * y for x, y in zip(a, b, strict=True))
    norm_a = math.sqrt(sum(x * x for x in a))
    norm_b = math.sqrt(sum(x * x for x in b))
    if norm_a == 0 or norm_b == 0:
        return 0.0
    return dot / (norm_a * norm_b)


_NODE_TYPE_TO_CLASS: dict[NodeType, type] = {
    NodeType.TOPIC: Topic,
    NodeType.FACT: Fact,
    NodeType.INFERENCE: Inference,
}

_CLASS_TO_NODE_TYPE: dict[type, NodeType] = {v: k for k, v in _NODE_TYPE_TO_CLASS.items()}


@dataclass
class _GraphStore:
    """All per-graph data bundled together."""

    documents: dict[str, RawDocument] = field(default_factory=dict)
    segments: dict[str, Segment] = field(default_factory=dict)
    nodes: dict[str, EpistemicNode] = field(default_factory=dict)
    edges: dict[str, NodeEdge] = field(default_factory=dict)
    # Endpoint indexes over `edges`: node id → the ids of edges at that endpoint.
    # Derived state — `_put_edge` and `_drop_edge` are their only writers, so
    # that no write path can update `edges` and forget these.
    by_src: dict[str, set[str]] = field(default_factory=dict)
    by_dst: dict[str, set[str]] = field(default_factory=dict)
    embeddings: dict[str, EmbeddingRecord] = field(default_factory=dict)
    # Item index over `embeddings`, on the same terms as the endpoint indexes:
    # derived state whose only writers are `_put_embedding` / `_drop_embedding`.
    by_item: dict[str, set[str]] = field(default_factory=dict)
    timelines: dict[str, Timeline] = field(default_factory=dict)
    metacontexts: dict[str, Metacontext] = field(default_factory=dict)
    # Relation-label records, keyed by `(name, kind)` — the pair edges
    # join on. Beside `metacontexts` rather than in `nodes` for the same reason:
    # vocabulary is not knowledge, and a node here would enter search, reflect
    # and merging, which would have the graph answering questions about its own
    # words.
    relation_labels: dict[tuple[str, str], RelationLabel] = field(default_factory=dict)
    # Verdicts about label pairs, append-only and never keyed: two
    # rows for one pair is a second agent disagreeing, which both survive.
    relation_verdicts: list[RelationVerdict] = field(default_factory=list)
    # Judges, and the ids the user has admitted (REVIEW_MODE.md §2.5). Their
    # own dict rather than entries in `nodes`, so `search` and `reflect` cannot
    # reach them: two agents with similar descriptions are not a topic to merge.
    agents: dict[str, Agent] = field(default_factory=dict)
    approved_agent_ids: list[str] = field(default_factory=list)
    # The seats the user confirmed a judge in (REVIEW_MODE.md §2.6), newest last.
    judge_confirmations: list[JudgeConfirmation] = field(default_factory=list)
    require_judge: bool | None = None
    # The decision journal (REVIEW_MODE.md §4). Append-only: nothing in this
    # module removes or replaces an entry, and the protocol offers no way to
    # ask. Scanned rather than indexed — unlike `edges`, it is read by review
    # rather than on the retrieval path, and an index nothing needs is a second
    # thing to keep correct.
    decisions: dict[str, DecisionRecord] = field(default_factory=dict)
    stores_since_reflect: int = 0
    reflect_threshold_override: int | None = None
    # The same pair for backups. Two counters rather than one because the two
    # are zeroed by different acts — reflecting clears one, a backup the other.
    stores_since_backup: int = 0
    backup_threshold_override: int | None = None
    # Reflects that completed with at least one store since the previous
    # reflect: the clock a deferral is measured on.
    reflect_round: int = 0
    last_reflect_attempt: ReflectAttempt | None = None
    merge_overrides: MergeOverrides = field(default_factory=MergeOverrides)
    deferral_overrides: DeferralOverrides = field(default_factory=DeferralOverrides)
    warning_overrides: WarningOverrides = field(default_factory=WarningOverrides)


def _put_embedding(g: _GraphStore, embedding: EmbeddingRecord) -> str:
    """Insert or replace an embedding and keep the item index exact.

    Same discipline as `_put_edge`: writes are upserts by id, so a record
    stored again under a different `item_id` has to leave the old entry.
    Without the index, fetching one item's vector walked every embedding in the
    graph — an O(N) scan inside a per-node loop, which is what made in-memory
    `reflect` quadratic in the same way the SurrealDB one was.
    """
    previous = g.embeddings.get(embedding.id)
    if previous is not None:
        _unindex_embedding(g, previous)
    g.embeddings[embedding.id] = embedding
    g.by_item.setdefault(embedding.item_id, set()).add(embedding.id)
    return embedding.id


def _unindex_embedding(g: _GraphStore, embedding: EmbeddingRecord) -> None:
    ids = g.by_item.get(embedding.item_id)
    if ids is None:
        return
    ids.discard(embedding.id)
    if not ids:
        del g.by_item[embedding.item_id]


def _drop_embedding(g: _GraphStore, embedding_id: str) -> None:
    embedding = g.embeddings.pop(embedding_id, None)
    if embedding is not None:
        _unindex_embedding(g, embedding)


def _index_edge(g: _GraphStore, edge: NodeEdge) -> None:
    g.by_src.setdefault(edge.src_id, set()).add(edge.id)
    g.by_dst.setdefault(edge.dst_id, set()).add(edge.id)


def _unindex_edge(g: _GraphStore, edge: NodeEdge) -> None:
    """Remove an edge's index entries, using the endpoints it currently has.

    Call this *before* re-pointing an edge in place; afterwards its old
    endpoints are unrecoverable and the entries under them become orphans.
    """
    for index, key in ((g.by_src, edge.src_id), (g.by_dst, edge.dst_id)):
        ids = index.get(key)
        if ids is None:
            continue
        ids.discard(edge.id)
        if not ids:
            # Drop the key rather than leave an empty set: on a long-lived graph
            # the index would otherwise accumulate an entry per node ever seen.
            del index[key]


def _put_edge(g: _GraphStore, edge: NodeEdge) -> str:
    """Insert or replace an edge and keep the endpoint indexes exact.

    Writes are upserts by id, so an edge stored again under different endpoints
    has to be un-indexed from the old ones first.
    """
    previous = g.edges.get(edge.id)
    if previous is not None:
        _unindex_edge(g, previous)
    g.edges[edge.id] = edge
    _index_edge(g, edge)
    return edge.id


def _drop_edge(g: _GraphStore, edge_id: str) -> None:
    edge = g.edges.pop(edge_id, None)
    if edge is not None:
        _unindex_edge(g, edge)


def _destroy_node(g: _GraphStore, node_id: str) -> None:
    """Remove a node and its embeddings outright. **Merge reversal only.**

    The one hard delete in this backend. Nothing else destroys a node —
    retirement is how things leave the active set, archival is an export — and
    this must never be reachable from an MCP tool (REVIEW_MODE.md §7.7). The
    embeddings go with it because the vector is stored per item, so removing the
    node alone strands an entry the index still returns.

    Refuses a node that still has edges. Reaching that state means the reversal
    guard let something through, and quietly dropping the edges would destroy
    the contradiction, tag or verdict the guard exists to protect.
    """
    incident = g.by_src.get(node_id, set()) | g.by_dst.get(node_id, set())
    if incident:
        raise ValueError(
            f"node {node_id} still has {len(incident)} edges and must not be "
            f"deleted: a hard delete would take them with it."
        )
    g.nodes.pop(node_id, None)
    for embedding_id in list(g.by_item.get(node_id, set())):
        _drop_embedding(g, embedding_id)
    g.by_src.pop(node_id, None)
    g.by_dst.pop(node_id, None)


def _decision_matches(
    record: DecisionRecord,
    *,
    agent_ids: Collection[str] | None,
    kinds: set[DecisionKind] | None,
    subject_id: str | None,
    subject_ids: Collection[str] | None,
    reviews: str | None,
    since: datetime | None,
    until: datetime | None,
) -> bool:
    """One row against the journal filters — the only place this backend says
    what they mean.

    Shared by `query_decisions` and `count_decisions_by_graph` because the two
    have to agree: a locator that counts a window differently from the reader it
    sends you to is worse than no locator. One predicate makes that
    agreement structural rather than a thing to remember.
    """
    return (
        (
            agent_ids is None
            or (record.judged_by is not None and record.judged_by.agent_id in agent_ids)
        )
        and (kinds is None or record.kind in kinds)
        and (subject_id is None or subject_id in record.subject_ids)
        and (subject_ids is None or any(subject in subject_ids for subject in record.subject_ids))
        and (reviews is None or record.reviews == reviews)
        and (since is None or record.decided_at >= since)
        and (until is None or record.decided_at < until)
    )


def _edges_at(
    g: _GraphStore,
    index: dict[str, set[str]],
    node_id: str,
    edge_type: EdgeType | None,
) -> list[NodeEdge]:
    """Edges at one endpoint, from the index rather than a scan of every edge.

    The type filter is applied after the index lookup: edges per node are few,
    so narrowing them costs nothing, while indexing by (node, type) would double
    the bookkeeping for no gain.
    """
    return _copy_all(
        edge
        for edge in (g.edges[edge_id] for edge_id in index.get(node_id, ()))
        if edge_type is None or edge.type == edge_type
    )


def _embeddings_at(g: _GraphStore, item_id: str, model_id: str | None) -> list[EmbeddingRecord]:
    """One item's embeddings, from the index rather than a scan.

    Model is filtered after the lookup, for the same reason the edge type is:
    an item has one embedding per model, so the list is tiny.
    """
    return [
        embedding
        for embedding in (g.embeddings[eid] for eid in g.by_item.get(item_id, ()))
        if model_id is None or embedding.model_id == model_id
    ]


class InMemoryStorage:
    """In-memory implementation of StorageBackend.

    Supports multiple named graphs. Each graph is an isolated _GraphStore.
    """

    def __init__(self, database: str = "default"):
        # Validated here, as every backend validates the graph it starts on, so
        # the first graph obeys the rule `switch_database` applies to every
        # later one.
        self._database: str = validate_graph_name(database)
        self._graphs: dict[str, _GraphStore] = {self._database: _GraphStore()}
        self._guard = make_graph_guard()

    # --- Lifecycle ---
    # No external connection to manage; these exist so the full StorageBackend
    # protocol is implemented and callers need no hasattr guards.

    async def connect(self) -> None:
        return None

    async def close(self) -> None:
        return None

    @property
    def _g(self) -> _GraphStore:
        """The active graph's data store."""
        return self._graphs[self._database]

    # Convenience accessors for the active graph's collections.
    # Useful for tests and introspection.

    @property
    def documents(self) -> dict[str, RawDocument]:
        return self._g.documents

    @property
    def segments(self) -> dict[str, Segment]:
        return self._g.segments

    @property
    def nodes(self) -> dict[str, EpistemicNode]:
        return self._g.nodes

    @property
    def edges(self) -> dict[str, NodeEdge]:
        return self._g.edges

    @property
    def embeddings(self) -> dict[str, EmbeddingRecord]:
        return self._g.embeddings

    @property
    def timelines(self) -> dict[str, Timeline]:
        return self._g.timelines

    @property
    def metacontexts(self) -> dict[str, Metacontext]:
        return self._g.metacontexts

    # --- Documents ---

    async def store_document(self, doc: RawDocument) -> str:
        self._g.documents[doc.id] = _store(doc)
        return doc.id

    async def get_document(self, doc_id: str) -> RawDocument | None:
        doc = self._g.documents.get(doc_id)
        return None if doc is None else _copy(doc)

    async def get_document_by_source(self, source: str) -> RawDocument | None:
        for doc in self._g.documents.values():
            if doc.source == source:
                return _copy(doc)
        return None

    async def query_documents(self) -> Sequence[RawDocument]:
        return _copy_all(self._g.documents.values())

    # --- Segments ---

    async def store_segment(self, segment: Segment) -> str:
        self._g.segments[segment.id] = _store(segment)
        return segment.id

    async def get_segments_for_document(self, doc_id: str) -> Sequence[Segment]:
        return _copy_all(s for s in self._g.segments.values() if s.source_id == doc_id)

    async def get_segments(self, segment_ids: Sequence[str]) -> dict[str, Segment]:
        found = {}
        for segment_id in dict.fromkeys(segment_ids):
            segment = self._g.segments.get(segment_id)
            if segment is not None:
                found[segment_id] = _copy(segment)
        return found

    async def query_segments(self) -> Sequence[Segment]:
        return _copy_all(self._g.segments.values())

    # --- Epistemic Nodes ---

    async def store_node(self, node: EpistemicNode) -> str:
        self._g.nodes[node.id] = _store(node)
        return node.id

    async def get_node(self, node_id: str) -> EpistemicNode | None:
        node = self._g.nodes.get(node_id)
        return None if node is None else _copy(node)

    async def get_nodes(self, node_ids: Sequence[str]) -> dict[str, EpistemicNode]:
        found = {}
        for node_id in dict.fromkeys(node_ids):
            node = self._g.nodes.get(node_id)
            if node is not None:
                found[node_id] = _copy(node)
        return found

    async def query_nodes(
        self,
        *,
        node_type: NodeType | None = None,
        status: NodeStatus = NodeStatus.ACTIVE,
        at_time: datetime | None = None,
    ) -> Sequence[EpistemicNode]:
        results = []
        for node in self._g.nodes.values():
            # Filter by type
            if node_type is not None:
                expected_class = _NODE_TYPE_TO_CLASS[node_type]
                if not isinstance(node, expected_class):
                    continue

            # Filter by status (when not doing temporal query)
            if at_time is None:
                if node.status != status:
                    continue
            elif not was_active_at(node, at_time):
                continue

            results.append(node)
        return _copy_all(results)

    async def get_node_by_content(
        self,
        content: str,
        *,
        node_type: NodeType | None = None,
        status: NodeStatus = NodeStatus.ACTIVE,
    ) -> EpistemicNode | None:
        """First active node with exactly this content (for exact-name upsert)."""
        for node in self._g.nodes.values():
            if node.status != status or node.content != content:
                continue
            if node_type is not None and not isinstance(node, _NODE_TYPE_TO_CLASS[node_type]):
                continue
            return _copy(node)
        return None

    async def query_changes(
        self,
        *,
        start: datetime,
        end: datetime,
        node_type: NodeType | None = None,
    ) -> Sequence[EpistemicNode]:
        results = []
        for node in self._g.nodes.values():
            if node_type is not None:
                expected_class = _NODE_TYPE_TO_CLASS[node_type]
                if not isinstance(node, expected_class):
                    continue

            born = start <= node.created_at < end
            retired = node.superseded_at is not None and start <= node.superseded_at < end
            # An earlier episode's retirement, or a return, is not visible in
            # the scalar pair — see the protocol docstring.
            in_episode = any(
                start <= ep.retired_at < end
                or (ep.restored_at is not None and start <= ep.restored_at < end)
                for ep in node.lifecycle
            )
            if born or retired or in_episode:
                results.append(node)
        return _copy_all(results)

    async def get_relation_kind(self, label: str) -> str | None:
        for edge in self._g.edges.values():
            if edge.type == EdgeType.RELATED and edge.label == label:
                return edge.kind
        return None

    async def count_nodes_by_type(
        self,
        *,
        status: NodeStatus = NodeStatus.ACTIVE,
    ) -> dict[NodeType, int]:
        counts = {nt: 0 for nt in NodeType}
        for node in self._g.nodes.values():
            if node.status != status:
                continue
            counts[_CLASS_TO_NODE_TYPE[type(node)]] += 1
        return counts

    async def count_nodes_without_metacontext(
        self,
        *,
        status: NodeStatus = NodeStatus.ACTIVE,
    ) -> int:
        with_metacontext = {
            edge.src_id for edge in self._g.edges.values() if edge.type == EdgeType.HAS_METACONTEXT
        }
        return sum(
            1
            for node in self._g.nodes.values()
            if node.status == status and node.id not in with_metacontext
        )

    # --- Edges ---

    async def store_edge(self, edge: NodeEdge) -> str:
        return _put_edge(self._g, _store(edge))

    async def delete_edge(self, edge_id: str) -> None:
        _drop_edge(self._g, edge_id)

    async def get_edges_from(
        self, node_id: str, *, edge_type: EdgeType | None = None
    ) -> Sequence[NodeEdge]:
        return _edges_at(self._g, self._g.by_src, node_id, edge_type)

    async def get_edges_to(
        self, node_id: str, *, edge_type: EdgeType | None = None
    ) -> Sequence[NodeEdge]:
        return _edges_at(self._g, self._g.by_dst, node_id, edge_type)

    async def get_edges_for(
        self,
        node_ids: Sequence[str],
        *,
        direction: EdgeDirection,
        edge_type: EdgeType | None = None,
    ) -> dict[str, list[NodeEdge]]:
        index = self._g.by_src if direction == "from" else self._g.by_dst
        return {
            node_id: _edges_at(self._g, index, node_id, edge_type)
            for node_id in dict.fromkeys(node_ids)
        }

    async def count_edges_by_type(self) -> dict[EdgeType, int]:
        counts = {et: 0 for et in EdgeType}
        for edge in self._g.edges.values():
            counts[edge.type] += 1
        return counts

    async def query_edges(self) -> Sequence[NodeEdge]:
        return _copy_all(self._g.edges.values())

    # --- Atomic compound operations ---

    def _migrate_edges_inplace(self, old_ids: set[str], new_id: str, *, status: NodeStatus) -> None:
        """Carry edges touching old_ids onto new_id, per `migration_disposition`.

        `status` is why the old node is being retired, and it decides each
        edge's fate: a correction (or a merge) re-points everything but history,
        review and judgments, while a world-change re-points nothing and copies
        only the metacontext and the tags. A judgment is anchored whatever
        the status — it was made against a wording, and no retirement leaves
        that wording in place.

        Drops self-loops (where two merged sources were connected) and collapses
        duplicate (src, dst, type) edges, keeping one per group. The new node is
        assumed to start with no edges, so dedup only tracks edges handled here.
        """
        survivors: dict[tuple[str, str, str], NodeEdge] = {}
        for edge in list(self._g.edges.values()):
            disposition = migration_disposition(edge.type, status)
            if disposition == "keep":
                continue
            if edge.src_id not in old_ids and edge.dst_id not in old_ids:
                continue
            new_src = new_id if edge.src_id in old_ids else edge.src_id
            new_dst = new_id if edge.dst_id in old_ids else edge.dst_id
            if new_src == edge.src_id and new_dst == edge.dst_id:
                continue
            signature = (new_src, new_dst, edge.type.value)
            survivor = survivors.get(signature)
            if new_src == new_dst or survivor is not None:
                # A copy that would collide simply is not made; a move has to
                # drop the edge, since leaving it would strand it on a retired
                # endpoint it no longer describes. What the dropped edge
                # *asserted* is kept: collapsing two provenance edges to one
                # document must not lose either one's periods.
                if survivor is not None:
                    survivor.validity = merged_validity(survivor.validity, edge.validity)
                if disposition == "move":
                    _drop_edge(self._g, edge.id)
                continue
            if disposition == "copy":
                # Rebuilt rather than `model_copy`d so `id` and `created_at`
                # come from their factories: this is a new edge made now, and
                # inheriting the original's identity would overwrite it.
                copied = _store(
                    NodeEdge(
                        **(
                            edge.model_dump(exclude={"id", "created_at"})
                            | {"src_id": new_src, "dst_id": new_dst}
                        ),
                    )
                )
                _put_edge(self._g, copied)
                survivors[signature] = copied
                continue
            # Un-index against the old endpoints while they are still readable.
            _unindex_edge(self._g, edge)
            edge.src_id = new_src
            edge.dst_id = new_dst
            _index_edge(self._g, edge)
            survivors[signature] = edge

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
        # Snapshot the active graph so any failure leaves it untouched.
        snapshot = copy.deepcopy(self._g)
        try:
            node = self._g.nodes.get(old_node.id)
            if node is None:
                raise KeyError(f"Node {old_node.id} not found")
            node.status = status
            node.superseded_at = superseded_at
            node.lifecycle = with_retirement(
                node.lifecycle,
                at=superseded_at,
                because=status,
                counterpart=new_node.id,
                judge=judge,
            )
            self._g.nodes[new_node.id] = _store(new_node)
            _put_embedding(self._g, _store(new_embedding))
            self._migrate_edges_inplace({old_node.id}, new_node.id, status=status)
            _put_edge(self._g, _store(lineage_edge))
            for edge in evidence_edges:
                _put_edge(self._g, _store(edge))
            for edge_id in clear_edge_ids:
                _drop_edge(self._g, edge_id)
        except Exception:
            self._graphs[self._database] = snapshot
            raise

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
        snapshot = copy.deepcopy(self._g)
        try:
            node = self._g.nodes.get(old_node.id)
            if node is None:
                raise KeyError(f"Node {old_node.id} not found")
            node.status = status
            node.superseded_at = superseded_at
            node.lifecycle = with_retirement(
                node.lifecycle,
                at=superseded_at,
                because=status,
                counterpart=existing_id,
                judge=judge,
            )
            # No new node, no embedding, no migration — the existing node stands.
            _put_edge(self._g, _store(lineage_edge))
            for edge in evidence_edges:
                _put_edge(self._g, _store(edge))
            for edge_id in clear_edge_ids:
                _drop_edge(self._g, edge_id)
        except Exception:
            self._graphs[self._database] = snapshot
            raise

    async def set_node_status_tx(
        self,
        nodes: Sequence[EpistemicNode],
        *,
        status: NodeStatus,
        at: datetime,
        edges: Sequence[NodeEdge] = (),
        judge: JudgeRef | None = None,
    ) -> None:
        returning = status is NodeStatus.ACTIVE
        snapshot = copy.deepcopy(self._g)
        try:
            for node in nodes:
                stored = self._g.nodes.get(node.id)
                if stored is None:
                    raise KeyError(f"Node {node.id} not found")
                stored.status = status
                stored.superseded_at = None if returning else at
                stored.lifecycle = (
                    with_return(stored.lifecycle, at=at, judge=judge)
                    if returning
                    else with_retirement(stored.lifecycle, at=at, because=status, judge=judge)
                )
            for edge in edges:
                _put_edge(self._g, _store(edge))
        except Exception:
            self._graphs[self._database] = snapshot
            raise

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
        snapshot = copy.deepcopy(self._g)
        try:
            self._g.nodes[merged_node.id] = _store(merged_node)
            _put_embedding(self._g, _store(merged_embedding))
            # Migrate before writing lineage edges so they are not re-pointed.
            self._migrate_edges_inplace(
                {s.id for s in source_nodes},
                merged_node.id,
                status=NodeStatus.MERGED,
            )
            for source in source_nodes:
                node = self._g.nodes.get(source.id)
                if node is None:
                    raise KeyError(f"Node {source.id} not found")
                node.status = NodeStatus.MERGED
                node.superseded_at = merged_at
                node.lifecycle = with_retirement(
                    node.lifecycle,
                    at=merged_at,
                    because=NodeStatus.MERGED,
                    counterpart=merged_node.id,
                    judge=judge,
                )
            for edge in lineage_edges:
                _put_edge(self._g, _store(edge))
            # After migration, so the flag stays on the source whose wording
            # went away rather than being re-pointed at the survivor.
            for edge in evidence_edges:
                _put_edge(self._g, _store(edge))
        except Exception:
            self._graphs[self._database] = snapshot
            raise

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
        snapshot = copy.deepcopy(self._g)
        try:
            # Deletions first: a restored edge may reuse a (src, dst, type) the
            # merge had moved onto the survivor, and the endpoint indexes are
            # exact rather than deduplicating.
            for edge_id in delete_edge_ids:
                _drop_edge(self._g, edge_id)
            for edge in restored_edges:
                _put_edge(self._g, _store(edge))
            for source in source_nodes:
                node = self._g.nodes.get(source.id)
                if node is None:
                    raise KeyError(f"Node {source.id} not found")
                node.status = NodeStatus.ACTIVE
                # Cleared rather than left: the field is the current-state
                # snapshot of the last retirement, and a node that is back in
                # the active set is not retired. The *history* stays in
                # `lifecycle`, which is what makes N cycles cost N episodes and
                # no flags (§7.6).
                node.superseded_at = None
                node.lifecycle = with_return(node.lifecycle, at=restored_at, judge=judge)
            _destroy_node(self._g, survivor.id)
        except Exception:
            self._graphs[self._database] = snapshot
            raise

    async def write_batch_tx(
        self,
        *,
        nodes: Sequence[EpistemicNode] = (),
        edges: Sequence[NodeEdge] = (),
        embeddings: Sequence[EmbeddingRecord] = (),
        timelines: Sequence[Timeline] = (),
    ) -> None:
        # Pure inserts with new ids → track and undo on failure (cheaper than a
        # full-graph snapshot). Timelines upsert, so undoing one means putting
        # back what was there rather than removing it: `None` records "there was
        # no row here", which is the same thing said about a fresh timeline.
        added_nodes: list[str] = []
        added_edges: list[str] = []
        added_embeddings: list[str] = []
        replaced_timelines: list[tuple[str, Timeline | None]] = []
        try:
            for node in nodes:
                self._g.nodes[node.id] = _store(node)
                added_nodes.append(node.id)
            for edge in edges:
                _put_edge(self._g, _store(edge))
                added_edges.append(edge.id)
            for timeline in timelines:
                replaced_timelines.append((timeline.id, self._g.timelines.get(timeline.id)))
                _put_timeline(self._g, timeline)
            for embedding in embeddings:
                _put_embedding(self._g, _store(embedding))
                added_embeddings.append(embedding.id)
        except Exception:
            for node_id in added_nodes:
                self._g.nodes.pop(node_id, None)
            for edge_id in added_edges:
                _drop_edge(self._g, edge_id)
            for embedding_id in added_embeddings:
                _drop_embedding(self._g, embedding_id)
            # Reversed: an id written twice in one batch must end up holding
            # what it held before the batch, not what it held mid-batch.
            for timeline_id, previous in reversed(replaced_timelines):
                if previous is None:
                    self._g.timelines.pop(timeline_id, None)
                else:
                    self._g.timelines[timeline_id] = previous
            raise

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
        """One timeline decision and the links it moved. See the protocol.

        `kind`, `counts` and `judge` describe the decision for the event log and
        change nothing here, which is why this backend reads none of them.

        Undoing means putting back what each id held, not removing it: the
        timeline upserts, and a retired link is a rewrite of an edge that was
        already there.
        """
        previous_timeline = self._g.timelines.get(timeline.id)
        previous_edges: list[tuple[str, NodeEdge | None]] = []
        try:
            _put_timeline(self._g, timeline)
            for edge in [*new_edges, *retired_edges]:
                previous_edges.append((edge.id, self._g.edges.get(edge.id)))
                _put_edge(self._g, _store(edge))
        except Exception:
            if previous_timeline is None:
                self._g.timelines.pop(timeline.id, None)
            else:
                self._g.timelines[timeline.id] = previous_timeline
            for edge_id, previous in reversed(previous_edges):
                if previous is None:
                    _drop_edge(self._g, edge_id)
                else:
                    _put_edge(self._g, previous)
            raise

    async def reopen_tx(
        self,
        decision: DecisionRecord,
        *,
        retired_edges: Sequence[NodeEdge] = (),
        relation_verdicts: Sequence[RelationVerdict] = (),
    ) -> None:
        """One withdrawn suppression and the row that records it. See the protocol.

        Undoing means putting each edge back as it was rather than removing it:
        a retired `assessed` edge is a rewrite of one that was already there.
        """
        previous_edges: list[tuple[str, NodeEdge | None]] = []
        appended = 0
        try:
            for edge in retired_edges:
                previous_edges.append((edge.id, self._g.edges.get(edge.id)))
                _put_edge(self._g, _store(edge))
            for verdict in relation_verdicts:
                self._g.relation_verdicts.append(_store(verdict))
                appended += 1
            self._g.decisions[decision.id] = _store(decision)
        except Exception:
            self._g.decisions.pop(decision.id, None)
            for _ in range(appended):
                self._g.relation_verdicts.pop()
            for edge_id, previous in reversed(previous_edges):
                if previous is None:
                    _drop_edge(self._g, edge_id)
                else:
                    _put_edge(self._g, previous)
            raise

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
        """Every record as given. See the protocol for what verbatim means here.

        Snapshot-and-restore on failure, the way the supersession transactions
        do it: a restore writes eleven collections and a partial one is a graph
        nothing would report as broken.

        Relation labels go straight into the dict rather than through
        `store_relation_label`, and verdicts are appended without the retry
        check: both of those derive, and deriving is what this method exists not
        to do.
        """
        snapshot = copy.deepcopy(self._g)
        try:
            for doc in documents:
                self._g.documents[doc.id] = _store(doc)
            for segment in segments:
                self._g.segments[segment.id] = _store(segment)
            for node in nodes:
                self._g.nodes[node.id] = _store(node)
            for edge in edges:
                _put_edge(self._g, _store(edge))
            for embedding in embeddings:
                _put_embedding(self._g, _store(embedding))
            for timeline in timelines:
                self._g.timelines[timeline.id] = _store(timeline)
            for mc in metacontexts:
                self._g.metacontexts[mc.id] = _store(mc)
            for label in relation_labels:
                self._g.relation_labels[(label.name, label.kind)] = _store(label)
            for verdict in relation_verdicts:
                self._g.relation_verdicts.append(_store(verdict))
            for record in decisions:
                self._g.decisions[record.id] = _store(record)
            for agent in agents:
                self._g.agents[agent.id] = _copy(agent)
        except Exception:
            self._graphs[self._database] = snapshot
            raise

    async def resegment_tx(
        self,
        document_id: str,
        segments: Sequence[Segment],
        *,
        segmentation: Mapping[str, Any],
    ) -> int:
        """A document's passages replaced, if nothing cites them. See the protocol.

        Atomic because nothing here awaits: the check and the writes run
        without yielding, so no other call on this event loop can store a node
        between them. Every refusal is raised before the first write, and the
        writes that follow are put back if one of them fails.
        """
        require_own_passages(document_id, segments)
        g = self._g
        document = g.documents.get(document_id)
        if document is None:
            raise KeyError(f"Document {document_id} not found")
        replaced = {sid: s for sid, s in g.segments.items() if s.source_id == document_id}
        citing = sum(1 for node in g.nodes.values() if node.source_id in replaced)
        if citing:
            raise PassagesCited(document_id=document_id, citing=citing)
        # Insert-only, as on the other backends, where the primary key refuses
        # it. An id this re-cut replaces is free to be used again.
        taken = sorted(s.id for s in segments if s.id in g.segments and s.id not in replaced)
        if taken:
            raise ValueError(f"a re-cut passage id is already stored: {', '.join(taken)}")

        try:
            for segment_id in replaced:
                del g.segments[segment_id]
            for segment in segments:
                g.segments[segment.id] = _store(segment)
            g.documents[document_id] = _store(
                document.model_copy(
                    update={"metadata": {**document.metadata, "segmentation": dict(segmentation)}}
                )
            )
        except Exception:
            for segment in segments:
                g.segments.pop(segment.id, None)
            g.segments.update(replaced)
            g.documents[document_id] = document
            raise
        return len(replaced)

    # --- Embeddings ---

    async def store_embedding(self, embedding: EmbeddingRecord) -> str:
        return _put_embedding(self._g, _store(embedding))

    async def get_embeddings_for_item(
        self, item_id: str, model_id: str | None = None
    ) -> Sequence[EmbeddingRecord]:
        return _copy_all(_embeddings_at(self._g, item_id, model_id))

    async def get_embeddings_for_items(
        self, item_ids: Sequence[str], *, model_id: str | None = None
    ) -> dict[str, list[EmbeddingRecord]]:
        return {
            item_id: _copy_all(_embeddings_at(self._g, item_id, model_id))
            for item_id in dict.fromkeys(item_ids)
        }

    async def vector_search(
        self,
        query_vector: list[float],
        model_id: str,
        *,
        k: int = 10,
        node_type: NodeType | None = None,
        statuses: frozenset[NodeStatus] = frozenset({NodeStatus.ACTIVE}),
    ) -> Sequence[tuple[str, float]]:
        candidates: list[tuple[str, float]] = []
        for emb in self._g.embeddings.values():
            if emb.model_id != model_id:
                continue
            node = self._g.nodes.get(emb.item_id)
            # Which nodes are retrievable is the caller's to say, and the
            # default keeps the old guard: retired nodes do not resurface
            # unless somebody asked for them by name. `{ACTIVE, HISTORICAL}` is
            # what makes a recurrence visible.
            if node is None or node.status not in statuses:
                continue
            if node_type is not None:
                expected_class = _NODE_TYPE_TO_CLASS[node_type]
                if not isinstance(node, expected_class):
                    continue
            similarity = _cosine_similarity(query_vector, emb.vector)
            candidates.append((emb.item_id, similarity))

        candidates.sort(key=lambda x: x[1], reverse=True)
        return candidates[:k]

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
        """BM25 over one corpus partition. See the protocol for the contract.

        Scored over every row of the partition and *then* filtered by status,
        which is the order SurrealDB's index imposes on the other backend: IDF
        counts the whole table whatever each row's status. Scoring only the
        active rows would be cheaper here and would compute different numbers
        from the same graph.

        Ties break on id. The engine's tie order is arbitrary, so this is
        stricter than parity requires — but a search that returns a different
        order on two identical runs is a bug report waiting to be written.
        """
        if not terms:
            return []

        if corpus == "segments":
            documents = {seg.id: seg.text for seg in self._g.segments.values()}
            eligible = set(documents)
        else:
            if node_type is None:
                raise ValueError(
                    "text_search(corpus='nodes') requires a node_type: BM25 "
                    "statistics are per node table, so a merged multi-type list "
                    "would sort incomparable scores."
                )
            expected_class = _NODE_TYPE_TO_CLASS[node_type]
            partition = [
                node for node in self._g.nodes.values() if isinstance(node, expected_class)
            ]
            documents = {node.id: node.content for node in partition}
            eligible = {node.id for node in partition if node.status in statuses}

        # `bm25_scores` returns every document the token match reached, scored
        # or floored — which is precisely the candidate set R8 partitions. The
        # zero rule is applied here rather than there so containment can rescue
        # a floored hit before it is dropped.
        candidates = [
            (doc_id, score)
            for doc_id, score in bm25_scores(documents, terms).items()
            if doc_id in eligible
        ]
        if not verify_containment:
            hits = [(doc_id, score) for doc_id, score in candidates if score > 0.0]
            hits.sort(key=lambda hit: (-hit[1], hit[0]))
            return hits[:k]

        return containment_first(candidates, documents, terms)[:k]

    async def get_nodes_by_source(
        self, source_ids: Sequence[str]
    ) -> dict[str, list[EpistemicNode]]:
        wanted = list(dict.fromkeys(source_ids))
        if not wanted:
            return {}
        by_source: dict[str, list[EpistemicNode]] = {sid: [] for sid in wanted}
        for node in self._g.nodes.values():
            if node.source_id in by_source:
                by_source[node.source_id].append(_copy(node))
        return by_source

    # --- Timelines ---

    async def store_timeline(self, timeline: Timeline) -> str:
        _put_timeline(self._g, timeline)
        return timeline.id

    async def get_timeline(self, timeline_id: str) -> Timeline | None:
        timeline = self._g.timelines.get(timeline_id)
        return None if timeline is None else _copy(timeline)

    async def query_timelines(self) -> Sequence[Timeline]:
        return _copy_all(self._g.timelines.values())

    # --- Metacontexts ---

    async def store_metacontext(self, mc: Metacontext) -> str:
        self._g.metacontexts[mc.id] = _store(mc)
        return mc.id

    async def get_metacontext(self, mc_id: str) -> Metacontext | None:
        mc = self._g.metacontexts.get(mc_id)
        return None if mc is None else _copy(mc)

    async def query_metacontexts(
        self,
        *,
        status: NodeStatus = NodeStatus.ACTIVE,
    ) -> Sequence[Metacontext]:
        return _copy_all(mc for mc in self._g.metacontexts.values() if mc.status == status)

    # --- Relation labels ---

    async def store_relation_label(self, label: RelationLabel) -> str:
        key = (label.name, label.kind)
        stored = recorded_relation_label(self._g.relation_labels.get(key), label)
        self._g.relation_labels[key] = _store(stored)
        return stored.id

    async def get_relation_label(self, name: str, kind: str) -> RelationLabel | None:
        label = self._g.relation_labels.get((name, kind))
        return None if label is None else _copy(label)

    async def query_relation_labels(self) -> Sequence[RelationLabel]:
        return _copy_all(self._g.relation_labels.values())

    # --- Relation verdicts ---

    async def record_relation_verdict(self, verdict: RelationVerdict) -> str:
        self._g.relation_verdicts.append(_store(verdict))
        return verdict.id

    async def judged_relation_pairs(self) -> set[tuple[str, str]]:
        return standing_relation_pairs(self._g.relation_verdicts)

    async def relation_verdicts_for(self, label_ids: Sequence[str]) -> Sequence[RelationVerdict]:
        wanted = set(label_ids)
        matching = [v for v in reversed(self._g.relation_verdicts) if set(v.label_ids) == wanted]
        matching.sort(key=lambda v: _utc_instant(v.decided_at), reverse=True)
        return _copy_all(matching)

    async def query_relation_verdicts(self) -> Sequence[RelationVerdict]:
        return _copy_all(self._g.relation_verdicts)

    # --- Reflection bookkeeping ---

    async def get_reflect_counter(self) -> int:
        return self._g.stores_since_reflect

    async def bump_reflect_counter(self) -> int:
        if self._g.stores_since_reflect >= MAX_COUNTER:
            raise OverflowError(f"reflect_counter reached maximum value {MAX_COUNTER}")
        self._g.stores_since_reflect += 1
        return self._g.stores_since_reflect

    async def set_reflect_counter(self, count: int) -> None:
        self._g.stores_since_reflect = validate_counter(count, name="reflect_counter")

    async def get_reflect_threshold_override(self) -> int | None:
        return self._g.reflect_threshold_override

    async def set_reflect_threshold_override(self, threshold: int | None) -> None:
        self._g.reflect_threshold_override = threshold

    async def get_reflect_round(self) -> int:
        return self._g.reflect_round

    async def set_reflect_round(self, round: int) -> None:
        self._g.reflect_round = validate_counter(round, name="reflect_round")

    async def complete_reflect_round(self) -> ReflectCompletion:
        # No await between the read and the writes, so nothing else on the
        # event loop can land between them: the in-memory store's lock is the
        # loop itself.
        g = self._g
        cleared = g.stores_since_reflect
        if cleared > 0 and g.reflect_round >= MAX_COUNTER:
            raise OverflowError(f"reflect_round reached maximum value {MAX_COUNTER}")
        g.last_reflect_attempt = completed_reflect_attempt()
        g.stores_since_reflect = 0
        if cleared > 0:
            g.reflect_round += 1
        return ReflectCompletion(stores_cleared=cleared, reflect_round=g.reflect_round)

    async def get_last_reflect_attempt(self) -> ReflectAttempt | None:
        return self._g.last_reflect_attempt

    async def set_last_reflect_attempt(self, attempt: ReflectAttempt) -> None:
        self._g.last_reflect_attempt = attempt

    # --- Backup bookkeeping ---

    async def get_backup_counter(self) -> int:
        return self._g.stores_since_backup

    async def bump_backup_counter(self) -> int:
        if self._g.stores_since_backup >= MAX_COUNTER:
            raise OverflowError(f"backup_counter reached maximum value {MAX_COUNTER}")
        self._g.stores_since_backup += 1
        return self._g.stores_since_backup

    async def reset_backup_counter(self) -> int:
        previous = self._g.stores_since_backup
        self._g.stores_since_backup = 0
        return previous

    async def set_backup_counter(self, count: int) -> None:
        self._g.stores_since_backup = validate_counter(count, name="backup_counter")

    async def get_backup_threshold_override(self) -> int | None:
        return self._g.backup_threshold_override

    async def set_backup_threshold_override(self, threshold: int | None) -> None:
        self._g.backup_threshold_override = threshold

    async def get_merge_overrides(self) -> MergeOverrides:
        return self._g.merge_overrides.model_copy()

    async def set_merge_overrides(self, overrides: MergeOverrides) -> None:
        self._g.merge_overrides = overrides.model_copy()

    async def get_deferral_overrides(self) -> DeferralOverrides:
        return self._g.deferral_overrides.model_copy()

    async def set_deferral_overrides(self, overrides: DeferralOverrides) -> None:
        self._g.deferral_overrides = overrides.model_copy()

    async def get_warning_overrides(self) -> WarningOverrides:
        return self._g.warning_overrides.model_copy(deep=True)

    async def set_warning_overrides(self, overrides: WarningOverrides) -> None:
        self._g.warning_overrides = overrides.model_copy(deep=True)

    # --- Agents ---

    async def get_agent(self, agent_id: str) -> Agent | None:
        agent = self._g.agents.get(agent_id)
        return None if agent is None else _copy(agent)

    async def upsert_agent(self, agent: Agent) -> None:
        self._g.agents[agent.id] = _copy(agent)

    async def list_agents(self) -> list[Agent]:
        return _copy_all(self._g.agents.values())

    async def delete_agent(self, agent_id: str) -> None:
        self._g.agents.pop(agent_id, None)

    async def judge_usage(self, agent_ids: Sequence[str]) -> JudgeUsage:
        keys = set(agent_ids)
        if not keys:
            return JudgeUsage()
        return JudgeUsage(
            decisions=sum(
                1
                for record in self._g.decisions.values()
                if record.judged_by is not None and record.judged_by.agent_id in keys
            ),
            nodes=sum(1 for node in self._g.nodes.values() if node_judge_ids(node) & keys),
            edges=sum(
                1
                for edge in self._g.edges.values()
                if edge.judged_by is not None and edge.judged_by.agent_id in keys
            ),
            relations=sum(
                1
                for row in (*self._g.relation_labels.values(), *self._g.relation_verdicts)
                if row.judged_by is not None and row.judged_by.agent_id in keys
            ),
        )

    async def get_approved_agent_ids(self) -> list[str]:
        return list(self._g.approved_agent_ids)

    async def set_approved_agent_ids(self, ids: list[str]) -> None:
        self._g.approved_agent_ids = list(ids)

    async def get_judge_confirmations(self) -> list[JudgeConfirmation]:
        return [c.model_copy() for c in self._g.judge_confirmations]

    async def set_judge_confirmations(self, confirmations: list[JudgeConfirmation]) -> None:
        self._g.judge_confirmations = [c.model_copy() for c in confirmations]

    async def get_require_judge(self) -> bool | None:
        return self._g.require_judge

    async def set_require_judge(self, required: bool | None) -> None:
        self._g.require_judge = required

    # --- The decision journal ---

    async def record_decision(self, record: DecisionRecord) -> str:
        self._g.decisions[record.id] = _store(record)
        return record.id

    async def get_decision(self, decision_id: str) -> DecisionRecord | None:
        record = self._g.decisions.get(decision_id)
        return None if record is None else _copy(record)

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
        wanted = set(kinds) if kinds is not None else None
        judges = None if agent_ids is None else set(agent_ids)
        subjects = None if subject_ids is None else set(subject_ids)
        matches = [
            record
            for record in self._g.decisions.values()
            if _decision_matches(
                record,
                agent_ids=judges,
                kinds=wanted,
                subject_id=subject_id,
                subject_ids=subjects,
                reviews=reviews,
                since=since,
                until=until,
            )
        ]
        # Newest first, ties broken by id. The tiebreak is arbitrary and that is
        # the point: a batch written in one call shares a timestamp to the
        # microsecond, and two backends free to order those differently would
        # make a parity test pass or fail on the clock.
        matches.sort(key=lambda record: (record.decided_at, record.id), reverse=True)
        return _copy_all(matches if limit is None else matches[:limit])

    async def reviewed_decision_ids(self, decision_ids: Sequence[str]) -> set[str]:
        targets = set(decision_ids)
        return {
            record.reviews
            for record in self._g.decisions.values()
            if record.reviews is not None and record.reviews in targets
        }

    async def count_decisions_by_graph(
        self,
        databases: Sequence[str],
        *,
        agent_ids: Sequence[str] | None = None,
        since: datetime | None = None,
        until: datetime | None = None,
    ) -> dict[str, int]:
        """Counts per named graph, by dict lookup — nothing is borrowed here.

        A graph this store has never seen is left out of the answer rather than
        counted zero, and asking about one must not bring it into existence:
        `.get`, never `self._graphs[...]`, which would create it.
        """
        counts: dict[str, int] = {}
        judges = None if agent_ids is None else set(agent_ids)
        for database in databases:
            graph = self._graphs.get(database)
            if graph is None:
                continue
            counts[database] = sum(
                1
                for record in graph.decisions.values()
                if _decision_matches(
                    record,
                    agent_ids=judges,
                    kinds=None,
                    subject_id=None,
                    subject_ids=None,
                    reviews=None,
                    since=since,
                    until=until,
                )
            )
        return counts

    # --- Multi-graph management ---

    @property
    def backend_name(self) -> str:
        return "memory"

    @property
    def location(self) -> str:
        return "in this process, written nowhere: the graphs go when the server exits"

    @property
    def current_database(self) -> str:
        return self._database

    async def list_databases(self) -> list[str]:
        return sorted(self._graphs.keys())

    @property
    def graph_guard(self) -> GraphGuard:
        return self._guard

    async def switch_database(self, database: str) -> None:
        validate_graph_name(database)
        async with self._guard.moving():
            if database not in self._graphs:
                self._graphs[database] = _GraphStore()
            self._database = database

    async def delete_database(self, database: str) -> None:
        validate_graph_name(database)
        if database == self._database:
            raise ValueError(f"Cannot delete the currently active graph '{database}'")
        if database not in self._graphs:
            raise KeyError(f"Graph '{database}' does not exist")
        del self._graphs[database]

    # --- Viz reads (cross-graph, no switching) ---

    # These take no `moving()` turn, and the asymmetry with SurrealDB is the
    # point: a dict lookup reads another graph without going near the active
    # one, so there is nothing to borrow and nothing to give back. Only
    # `switch_database` moves anything here.

    async def viz_list_nodes(
        self,
        database: str,
        *,
        historical_status: NodeStatus = NodeStatus.ACTIVE,
    ) -> Sequence[EpistemicNode]:
        graph = self._graphs.get(database)
        if graph is None:
            return []
        return [n for n in graph.nodes.values() if n.status == historical_status]

    async def viz_list_edges(
        self,
        database: str,
    ) -> Sequence[NodeEdge]:
        graph = self._graphs.get(database)
        if graph is None:
            return []
        return list(graph.edges.values())

    async def viz_list_timelines(
        self,
        database: str,
    ) -> Sequence[Timeline]:
        graph = self._graphs.get(database)
        if graph is None:
            return []
        return _copy_all(graph.timelines.values())

    async def viz_list_metacontexts(
        self,
        database: str,
    ) -> Sequence[Metacontext]:
        graph = self._graphs.get(database)
        if graph is None:
            return []
        return _copy_all(mc for mc in graph.metacontexts.values() if mc.status == NodeStatus.ACTIVE)

    async def viz_list_relation_labels(
        self,
        database: str,
    ) -> Sequence[RelationLabel]:
        graph = self._graphs.get(database)
        if graph is None:
            return []
        return _copy_all(graph.relation_labels.values())

    async def viz_list_decisions(
        self,
        database: str,
        *,
        kinds: Sequence[DecisionKind] | None = None,
    ) -> Sequence[DecisionRecord]:
        graph = self._graphs.get(database)
        if graph is None:
            return []
        wanted = None if kinds is None else set(kinds)
        matches = [
            record for record in graph.decisions.values() if wanted is None or record.kind in wanted
        ]
        # The order `query_decisions` answers in, tie-broken the same way.
        matches.sort(key=lambda record: (record.decided_at, record.id), reverse=True)
        return _copy_all(matches)

    async def viz_list_embeddings(
        self,
        database: str,
        *,
        item_ids: Sequence[str] | None = None,
        model_id: str | None = None,
    ) -> Sequence[EmbeddingRecord]:
        graph = self._graphs.get(database)
        if graph is None:
            return []
        if item_ids is None:
            return _copy_all(
                embedding
                for embedding in graph.embeddings.values()
                if model_id is None or embedding.model_id == model_id
            )
        # Asked by item, the read goes through the item index, as
        # `get_embeddings_for_items` does on the active graph.
        return _copy_all(
            embedding
            for item_id in dict.fromkeys(item_ids)
            for embedding in _embeddings_at(graph, item_id, model_id)
        )
