"""Tests for InstrumentedStorage multi-graph pass-through and events."""

from datetime import UTC, datetime

import pytest

from epimemer.core.seat import JudgeConfirmation
from epimemer.core.types import (
    EdgeType,
    EmbeddingRecord,
    Fact,
    Inference,
    NodeEdge,
    NodeStatus,
    RawDocument,
    Segment,
    Timeline,
    Topic,
    lineage_edge_type_for,
)
from epimemer.pipelines.timeline.functions import add_timepoint
from epimemer.storage.memory import InMemoryStorage
from epimemer.storage.protocol import PassagesCited, TimelineConflict
from epimemer.visualization import instrumented_storage as instrumented_storage_mod
from epimemer.visualization.event_bus import create_event_bus
from epimemer.visualization.events import (
    EdgeStored,
    GraphSwitched,
    NodeStatusChanged,
    NodeStored,
    SegmentStored,
    TimelineStored,
    node_to_view,
)
from epimemer.visualization.instrumented_storage import instrument_storage


@pytest.fixture
def bus():
    return create_event_bus()


class TestLifecyclePassThrough:
    """The server calls connect/close unconditionally, so the wrapper must
    forward them to the inner backend (no hasattr guard, no __getattr__)."""

    async def test_connect_close_delegate_to_inner(self, bus):
        calls: list[str] = []

        class SpyStorage(InMemoryStorage):
            async def connect(self) -> None:
                calls.append("connect")

            async def close(self) -> None:
                calls.append("close")

        wrapped = instrument_storage(SpyStorage(), bus)
        await wrapped.connect()
        await wrapped.close()
        assert calls == ["connect", "close"]


class TestTagTopicEmission:
    """Regression: tag/entity Topics have source_id=None. The write path and the
    viz view model must both tolerate that: a topic node created from a tag
    must never crash a write.
    """

    def test_node_to_view_allows_none_source_id(self):
        """NodeView must accept a Topic with no segment origin (tag/entity topic).

        Previously NodeView.source_id was a non-nullable str, so converting a tag
        Topic raised ValidationError even though Topic.source_id is str | None.
        """
        tag = Topic(content="ledger-agent", source_id=None, extraction_method="agent:tag")
        view = node_to_view(tag, "test-graph")
        assert view.source_id is None
        assert view.content == "ledger-agent"

    async def test_write_batch_tx_with_untagged_topic_commits_and_emits(self, bus):
        """The real smoke-test scenario: a source_id=None Topic goes through
        write_batch_tx. It must commit and emit a NodeStored, not raise.
        """
        inner = InMemoryStorage()
        wrapped = instrument_storage(inner, bus)
        received: list[NodeStored] = []
        bus.subscribe(NodeStored, handler=lambda e: received.append(e))

        tag = Topic(content="smoke-test", source_id=None, extraction_method="agent:tag")
        await wrapped.write_batch_tx(nodes=[tag])

        assert await wrapped.get_node(tag.id) is not None  # committed
        assert len(received) == 1  # emitted
        assert received[0].node.source_id is None

    async def test_write_batch_tx_survives_emit_failure(self, bus, monkeypatch):
        """A committed write must never be reported as failed because event
        emission threw. Otherwise a retrying caller duplicates every node.

        We force the producer-side view construction to raise (the exact spot the
        original bug lived) and assert the write still commits silently.
        """
        inner = InMemoryStorage()
        wrapped = instrument_storage(inner, bus)

        def boom(node, graph):
            raise RuntimeError("viz conversion blew up")

        monkeypatch.setattr(instrumented_storage_mod, "node_to_view", boom)

        node = Topic(content="t", source_id="s1")
        await wrapped.write_batch_tx(nodes=[node])  # must not raise

        assert await wrapped.get_node(node.id) is not None  # still committed

    async def test_write_batch_tx_survives_emit_failure_with_subscriber(self, bus, monkeypatch):
        inner = InMemoryStorage()
        wrapped = instrument_storage(inner, bus)
        received: list = []
        bus.subscribe(handler=received.append)

        def boom(node, graph):
            raise RuntimeError("viz conversion blew up")

        monkeypatch.setattr(instrumented_storage_mod, "node_to_view", boom)

        node = Topic(content="t", source_id="s1")
        await wrapped.write_batch_tx(nodes=[node])

        assert await wrapped.get_node(node.id) is not None

    async def test_zero_subscribers_skips_view_conversion(self, bus, monkeypatch):
        inner = InMemoryStorage()
        wrapped = instrument_storage(inner, bus)

        def boom(*_args, **_kwargs):
            raise AssertionError("view conversion should be skipped without subscribers")

        monkeypatch.setattr(instrumented_storage_mod, "node_to_view", boom)
        monkeypatch.setattr(instrumented_storage_mod, "timeline_to_view", boom)

        topic = Topic(content="quiet", source_id="s1")
        await wrapped.store_node(topic)
        await wrapped.store_timeline(Timeline(name="quiet-tl"))

        assert await wrapped.get_node(topic.id) is not None

    async def test_set_node_status_tx_publishes_edges_and_counts(self, bus):
        from epimemer.visualization.events import GraphActionRecorded

        inner = InMemoryStorage()
        wrapped = instrument_storage(inner, bus)
        edges_seen: list[EdgeStored] = []
        actions_seen: list[GraphActionRecorded] = []
        bus.subscribe(EdgeStored, handler=edges_seen.append)
        bus.subscribe(GraphActionRecorded, handler=actions_seen.append)

        node = Fact(content="claim", source_id="s1")
        await wrapped.store_node(node)
        extra = NodeEdge(src_id=node.id, dst_id="doc1", type=EdgeType.SOURCED_FROM)
        await wrapped.set_node_status_tx(
            [node],
            status=NodeStatus.ACTIVE,
            at=datetime.now(UTC),
            edges=[extra],
        )

        assert [e.edge.edge_id for e in edges_seen] == [extra.id]
        assert len(actions_seen) == 1
        assert actions_seen[0].counts == {"nodes": 1, "edges": 1}


class TestSupersessionCounterpart:
    """Counterpart ids: a retirement event has to say *by whom*.

    The relation also arrives as an `EdgeStored` a moment later, so a consumer
    could in principle join the two by their adjacency in the stream. That join
    breaks as soon as anything interleaves, which is why the id belongs on the
    event that reports the retirement.
    """

    async def _superseded(self, bus, *, status):
        inner = InMemoryStorage()
        wrapped = instrument_storage(inner, bus)
        received: list[NodeStatusChanged] = []
        bus.subscribe(NodeStatusChanged, handler=lambda e: received.append(e))

        old = Fact(content="Leningrad is the city's name", source_id="s1")
        new = Fact(content="Saint Petersburg is the city's name", source_id="s1")
        await wrapped.store_node(old)
        await wrapped.supersede_node_tx(
            old,
            new,
            EmbeddingRecord(item_id=new.id, model_id="test", vector=[1.0, 0.0]),
            NodeEdge(src_id=old.id, dst_id=new.id, type=lineage_edge_type_for(status)),
            status=status,
            superseded_at=datetime.now(UTC),
        )
        return old, new, received

    async def test_node_status_changed_names_the_superseding_node(self, bus):
        old, new, received = await self._superseded(bus, status=NodeStatus.CORRECTED)

        assert [e.node_id for e in received] == [old.id]
        assert received[0].counterpart == new.id

    async def test_world_change_names_the_node_that_followed_it(self, bus):
        """A world-change and a correction are opposite acts and both need
        the counterpart — the status says which act it was, the id says with what."""
        old, new, received = await self._superseded(bus, status=NodeStatus.HISTORICAL)

        assert received[0].new_status == NodeStatus.HISTORICAL.value
        assert received[0].counterpart == new.id

    async def test_supersede_by_existing_names_the_existing_node(self, bus):
        inner = InMemoryStorage()
        wrapped = instrument_storage(inner, bus)
        received: list[NodeStatusChanged] = []
        bus.subscribe(NodeStatusChanged, handler=lambda e: received.append(e))

        old = Fact(content="the earlier claim", source_id="s1")
        winner = Fact(content="the claim that stands", source_id="s1")
        await wrapped.store_node(old)
        await wrapped.store_node(winner)
        await wrapped.supersede_by_existing_tx(
            old,
            winner.id,
            NodeEdge(src_id=old.id, dst_id=winner.id, type=EdgeType.SUPERSEDED_BY),
            status=NodeStatus.CORRECTED,
            superseded_at=datetime.now(UTC),
        )

        assert [e.counterpart for e in received] == [winner.id]

    async def test_merge_names_the_target_every_source_went_into(self, bus):
        """Same defect, same shape: without the id, "merged" says a node left the
        active set and not where its content ended up."""
        inner = InMemoryStorage()
        wrapped = instrument_storage(inner, bus)
        received: list[NodeStatusChanged] = []
        bus.subscribe(NodeStatusChanged, handler=lambda e: received.append(e))

        sources = [Fact(content=f"duplicate {i}", source_id="s1") for i in range(2)]
        for node in sources:
            await wrapped.store_node(node)
        merged = Fact(content="the one kept", source_id="s1")
        await wrapped.merge_nodes_tx(
            sources,
            merged,
            EmbeddingRecord(item_id=merged.id, model_id="test", vector=[1.0, 0.0]),
            [NodeEdge(src_id=s.id, dst_id=merged.id, type=EdgeType.MERGED_INTO) for s in sources],
            merged_at=datetime.now(UTC),
        )

        assert {e.node_id for e in received} == {s.id for s in sources}
        assert {e.counterpart for e in received} == {merged.id}

    async def test_merge_publishes_the_flags_it_wrote_on_dependents(self, bus):
        """Both supersession paths publish their evidence edges; a merge writes
        the same kind of flag and the dashboard has to see it, or the live
        graph is missing an edge the store has."""
        inner = InMemoryStorage()
        wrapped = instrument_storage(inner, bus)
        received: list[EdgeStored] = []
        bus.subscribe(EdgeStored, handler=lambda e: received.append(e))

        sources = [Fact(content=f"duplicate {i}", source_id="s1") for i in range(2)]
        for node in sources:
            await wrapped.store_node(node)
        merged = Fact(content="the one kept", source_id="s1")
        dependent = Inference(content="what rests on them", source_id="s1")
        await wrapped.store_node(dependent)
        flag = NodeEdge(
            src_id=sources[0].id,
            dst_id=dependent.id,
            type=EdgeType.EVIDENCE_MERGED,
        )
        await wrapped.merge_nodes_tx(
            sources,
            merged,
            EmbeddingRecord(item_id=merged.id, model_id="test", vector=[1.0, 0.0]),
            [NodeEdge(src_id=s.id, dst_id=merged.id, type=EdgeType.MERGED_INTO) for s in sources],
            merged_at=datetime.now(UTC),
            evidence_edges=[flag],
        )

        assert flag.id in {event.edge.edge_id for event in received}


class TestMultiGraphPassThrough:
    """Verify InstrumentedStorage correctly passes through multi-graph operations."""

    async def test_wrapping_memory_current_database(self, bus):
        inner = InMemoryStorage()
        wrapped = instrument_storage(inner, bus)
        assert wrapped.current_database == "default"

    async def test_wrapping_memory_list_databases(self, bus):
        inner = InMemoryStorage()
        wrapped = instrument_storage(inner, bus)
        assert await wrapped.list_databases() == ["default"]

    async def test_wrapping_memory_switch_database(self, bus):
        inner = InMemoryStorage()
        wrapped = instrument_storage(inner, bus)
        await wrapped.switch_database("second")
        assert wrapped.current_database == "second"
        assert "second" in await wrapped.list_databases()

    async def test_wrapping_memory_delete_database(self, bus):
        inner = InMemoryStorage()
        wrapped = instrument_storage(inner, bus)
        await wrapped.switch_database("to-delete")
        await wrapped.switch_database("default")
        await wrapped.delete_database("to-delete")
        assert "to-delete" not in await wrapped.list_databases()

    async def test_switch_database_emits_graph_switched(self, bus):
        inner = InMemoryStorage()
        wrapped = instrument_storage(inner, bus)
        received: list[GraphSwitched] = []
        bus.subscribe(GraphSwitched, handler=lambda e: received.append(e))

        await wrapped.switch_database("new-graph")

        assert len(received) == 1
        assert received[0].previous_graph == "default"
        assert received[0].new_graph == "new-graph"
        assert received[0].graph == "new-graph"

    async def test_viz_list_nodes_passthrough(self, bus):
        inner = InMemoryStorage()
        wrapped = instrument_storage(inner, bus)

        t = Topic(content="Test", source_id="s1")
        await wrapped.store_node(t)

        nodes = await wrapped.viz_list_nodes("default")
        assert len(nodes) == 1
        assert nodes[0].id == t.id

    async def test_viz_list_nodes_cross_graph_does_not_switch(self, bus):
        """Viz reads via InstrumentedStorage don't affect active graph."""
        inner = InMemoryStorage()
        wrapped = instrument_storage(inner, bus)

        await wrapped.switch_database("other")
        t = Topic(content="Other", source_id="s1")
        await wrapped.store_node(t)
        await wrapped.switch_database("default")

        nodes = await wrapped.viz_list_nodes("other")
        assert len(nodes) == 1
        assert wrapped.current_database == "default"


class TestTimelineEvents:
    """A timeline panel fed only by the load-time snapshot goes stale the moment
    an agent adds a timepoint, so every timeline write must announce itself."""

    async def test_store_timeline_emits_the_whole_timeline(self, bus):
        inner = InMemoryStorage()
        wrapped = instrument_storage(inner, bus)
        received: list[TimelineStored] = []
        bus.subscribe(TimelineStored, handler=lambda e: received.append(e))

        timeline, _ = add_timepoint(
            Timeline(name="History"),
            start=datetime(2024, 1, 1, tzinfo=UTC),
            label="the beginning",
        )
        await wrapped.store_timeline(timeline)

        assert len(received) == 1
        view = received[0].timeline
        assert view.name == "History"
        assert received[0].graph == "default"
        assert [tp.label for tp in view.timepoints] == ["the beginning"]

    async def test_appending_a_timepoint_emits_the_new_state(self, bus):
        """Adding a timepoint re-stores the timeline, and the event must carry
        the timeline as it now is — a viewer applying the event replaces its
        copy rather than merging, so a stale payload would lose the new point."""
        inner = InMemoryStorage()
        wrapped = instrument_storage(inner, bus)
        received: list[TimelineStored] = []
        bus.subscribe(TimelineStored, handler=lambda e: received.append(e))

        timeline = Timeline(name="History")
        await wrapped.store_timeline(timeline)
        stored = await wrapped.get_timeline(timeline.id)
        extended, _ = add_timepoint(stored, start=datetime(2024, 6, 1, tzinfo=UTC))
        await wrapped.store_timeline(extended)

        assert [len(e.timeline.timepoints) for e in received] == [0, 1]
        assert received[1].timeline.timeline_id == timeline.id

    async def test_a_refused_write_announces_nothing(self, bus):
        """A stale copy is refused by the store, and a viewer told about it would
        draw a point the store does not hold."""
        inner = InMemoryStorage()
        wrapped = instrument_storage(inner, bus)
        received: list[TimelineStored] = []
        bus.subscribe(TimelineStored, handler=lambda e: received.append(e))

        timeline = Timeline(name="History")
        await wrapped.store_timeline(timeline)
        stale, _ = add_timepoint(timeline, start=datetime(2024, 6, 1, tzinfo=UTC))
        with pytest.raises(TimelineConflict):
            await wrapped.store_timeline(stale)

        assert [len(e.timeline.timepoints) for e in received] == [0]

    async def test_vague_timepoints_survive_conversion_without_a_start(self, bus):
        """A label-only timepoint must reach the frontend with start unset. If
        conversion invented a date the panel would plot it on the axis as fact."""
        inner = InMemoryStorage()
        wrapped = instrument_storage(inner, bus)
        received: list[TimelineStored] = []
        bus.subscribe(TimelineStored, handler=lambda e: received.append(e))

        timeline, _ = add_timepoint(Timeline(name="History"), label="during the Renaissance")
        await wrapped.store_timeline(timeline)

        [point] = received[0].timeline.timepoints
        assert point.start is None
        assert point.end is None
        assert point.label == "during the Renaissance"

    async def test_viz_list_timelines_passes_through(self, bus):
        inner = InMemoryStorage()
        wrapped = instrument_storage(inner, bus)
        await wrapped.store_timeline(Timeline(name="History"))

        listed = await wrapped.viz_list_timelines("default")
        assert [t.name for t in listed] == ["History"]


class TestAggregatePassThrough:
    """Read-only aggregate queries must pass through the instrumentation wrapper."""

    async def test_count_nodes_by_type(self, bus):
        from epimemer.core.types import Fact, NodeType

        inner = InMemoryStorage()
        wrapped = instrument_storage(inner, bus)
        await wrapped.store_node(Topic(content="t", source_id="s1"))
        await wrapped.store_node(Fact(content="f", source_id="s1"))

        counts = await wrapped.count_nodes_by_type()
        assert counts[NodeType.TOPIC] == 1
        assert counts[NodeType.FACT] == 1

    async def test_count_edges_by_type(self, bus):
        from epimemer.core.types import EdgeType, NodeEdge

        inner = InMemoryStorage()
        wrapped = instrument_storage(inner, bus)
        await wrapped.store_edge(NodeEdge(src_id="a", dst_id="b", type=EdgeType.SUPPORTS))

        counts = await wrapped.count_edges_by_type()
        assert counts[EdgeType.SUPPORTS] == 1


def test_wrapper_implements_full_storage_protocol(bus):
    """Guard: the instrumentation wrapper must expose every StorageBackend method.

    InstrumentedStorage delegates explicitly (no __getattr__ fallback), so a new
    protocol method that isn't wrapped silently breaks at runtime. This fails fast.
    """
    from epimemer.storage.protocol import StorageBackend

    wrapped = instrument_storage(InMemoryStorage(), bus)
    protocol_members = [name for name in dir(StorageBackend) if not name.startswith("_")]
    missing = [name for name in protocol_members if not hasattr(wrapped, name)]
    assert missing == [], f"InstrumentedStorage missing protocol members: {missing}"


def test_wrapper_takes_the_same_arguments_as_the_protocol(bus):
    """Presence is not enough — the wrapper re-declares every parameter by hand.

    A protocol method that *gains* or *renames* one leaves the wrapper accepting
    the old shape and raising `TypeError` from inside a search, which the
    membership check above cannot see. That is not hypothetical: `text_search`
    went from `status` to `statuses` under history-by-default retrieval and this wrapper kept the
    singular, so every visualised search would have failed on the keyword.
    """
    import inspect

    from epimemer.storage.protocol import StorageBackend

    wrapped = instrument_storage(InMemoryStorage(), bus)
    drifted = {}
    for name in dir(StorageBackend):
        if name.startswith("_"):
            continue
        declared = getattr(StorageBackend, name)
        if not callable(declared):
            continue
        expected = list(inspect.signature(declared).parameters)[1:]  # drop `self`
        actual = list(inspect.signature(getattr(wrapped, name)).parameters)
        if expected != actual:
            drifted[name] = (expected, actual)

    assert drifted == {}, f"the wrapper's arguments have drifted from the protocol's: {drifted}"


class TestJudgeConfirmationsPassThrough:
    """The wrapper forwards the confirmation list to the backend it wraps."""

    async def test_set_and_get_reach_the_inner_backend(self, bus):
        inner = InMemoryStorage()
        wrapped = instrument_storage(inner, bus)
        confirmation = JudgeConfirmation(
            session_id="conv-1",
            agent_id="critic",
            client_name="claude-code",
            model="claude-opus-5-5",
            confirmed_at=datetime(2026, 9, 28, tzinfo=UTC),
        )

        await wrapped.set_judge_confirmations([confirmation])

        assert await inner.get_judge_confirmations() == [confirmation]
        assert await wrapped.get_judge_confirmations() == [confirmation]


class TestResegmentEvents:
    """A re-cut is announced the way the first cut was: one `SegmentStored`
    per new passage, and nothing at all when it is refused."""

    CONTENT = "Alpha beta gamma delta. Epsilon zeta eta theta."

    async def _wrapped_with_document(self, bus):
        inner = InMemoryStorage()
        await inner.store_document(RawDocument(id="d1", content=self.CONTENT))
        await inner.store_segment(
            Segment(
                id="s-old",
                source_id="d1",
                text=self.CONTENT,
                span_start=0,
                span_end=len(self.CONTENT),
            )
        )
        received: list[SegmentStored] = []
        bus.subscribe(SegmentStored, handler=lambda e: received.append(e))
        return inner, instrument_storage(inner, bus), received

    def _halves(self) -> list[Segment]:
        split = self.CONTENT.index("Epsilon")
        return [
            Segment(
                id="s1",
                source_id="d1",
                text=self.CONTENT[: split - 1],
                span_start=0,
                span_end=split - 1,
            ),
            Segment(
                id="s2",
                source_id="d1",
                text=self.CONTENT[split:],
                span_start=split,
                span_end=len(self.CONTENT),
            ),
        ]

    async def test_the_new_passages_are_announced_and_the_count_returned(self, bus):
        _, wrapped, received = await self._wrapped_with_document(bus)

        replaced = await wrapped.resegment_tx(
            "d1", self._halves(), segmentation={"strategy": "agent", "passages": 2, "history": []}
        )

        assert replaced == 1
        assert [(e.segment_id, e.source_id) for e in received] == [("s1", "d1"), ("s2", "d1")]

    async def test_a_refused_recut_announces_nothing(self, bus):
        inner, wrapped, received = await self._wrapped_with_document(bus)
        await inner.store_node(Fact(content="Alpha", source_id="s-old"))

        with pytest.raises(PassagesCited):
            await wrapped.resegment_tx(
                "d1",
                self._halves(),
                segmentation={"strategy": "agent", "passages": 2, "history": []},
            )

        assert received == []


class TestMaterialEventsNameTheirGraph:
    """A document, a segment and an embedding are stored in one graph, and the
    event says which, so the hub's graph filter keeps a viewer of another graph
    from receiving their previews. Every route that publishes one is here."""

    GRAPH = "games"
    TEXT = "A passage only a viewer of this graph should read."

    async def _in_graph(self, bus):
        inner = InMemoryStorage()
        await inner.switch_database(self.GRAPH)
        await inner.store_document(RawDocument(id="d1", content=self.TEXT))
        received: list = []
        bus.subscribe(handler=lambda e: received.append(e))
        return instrument_storage(inner, bus), received

    def _segment(self, segment_id: str) -> Segment:
        return Segment(
            id=segment_id, source_id="d1", text=self.TEXT, span_start=0, span_end=len(self.TEXT)
        )

    def _embedding(self) -> EmbeddingRecord:
        return EmbeddingRecord(item_id="n1", model_id="test-model", vector=[0.1, 0.2])

    async def test_a_stored_document_names_its_graph(self, bus):
        wrapped, received = await self._in_graph(bus)

        await wrapped.store_document(RawDocument(id="d2", content=self.TEXT))

        assert [(e.event_type, e.graph) for e in received] == [("document_stored", self.GRAPH)]

    async def test_a_stored_segment_names_its_graph(self, bus):
        wrapped, received = await self._in_graph(bus)

        await wrapped.store_segment(self._segment("s1"))

        assert [(e.event_type, e.graph) for e in received] == [("segment_stored", self.GRAPH)]

    async def test_a_recut_segment_names_its_graph(self, bus):
        wrapped, received = await self._in_graph(bus)
        await wrapped.store_segment(self._segment("s-old"))
        received.clear()

        await wrapped.resegment_tx(
            "d1",
            [self._segment("s1")],
            segmentation={"strategy": "agent", "passages": 1, "history": []},
        )

        assert [(e.event_type, e.graph) for e in received] == [("segment_stored", self.GRAPH)]

    async def test_a_stored_embedding_names_its_graph(self, bus):
        wrapped, received = await self._in_graph(bus)

        await wrapped.store_embedding(self._embedding())

        assert [(e.event_type, e.graph) for e in received] == [("embedding_stored", self.GRAPH)]

    async def test_an_embedding_in_a_batch_names_its_graph(self, bus):
        wrapped, received = await self._in_graph(bus)

        await wrapped.write_batch_tx(embeddings=[self._embedding()])

        embedded = [e for e in received if e.event_type == "embedding_stored"]
        assert [e.graph for e in embedded] == [self.GRAPH]
