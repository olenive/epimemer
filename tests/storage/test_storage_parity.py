"""Backend-parity tests for the StorageBackend protocol.

Every test here runs against **every** backend. Bugs have survived precisely
because `InMemoryStorage` and `SurrealDBStorage` diverged and only the
in-memory one was exercised: the in-memory store upserts via dict assignment,
while SurrealDB used `INSERT INTO`, which a UNIQUE index on `uid` causes to be
*silently ignored* on re-store.

Anything the protocol promises but the backends could implement
differently belongs in this file.
"""

import contextlib
import os
from datetime import UTC, datetime, timedelta, timezone

import pytest
from pydantic import ValidationError

from epimemer.core.seat import JudgeConfirmation
from epimemer.core.temporal import (
    IntervalBasis,
    NamedInstant,
    PreciseInstant,
    UnboundedInstant,
    UnknownInstant,
    ValidityInterval,
)
from epimemer.core.types import (
    Agent,
    BoundChange,
    CalendarRule,
    ConstraintRetirement,
    DecisionKind,
    DecisionRecord,
    EdgeType,
    EmbeddingRecord,
    Fact,
    Inference,
    JudgeRef,
    JudgeUsage,
    Metacontext,
    NodeEdge,
    NodeStatus,
    NodeType,
    OrderingConstraint,
    OrderingEdge,
    PeriodicRule,
    RawDocument,
    Recurrence,
    RecurrenceBounds,
    RecurrenceException,
    RelationLabel,
    RelationVerdict,
    Segment,
    TemporalContradiction,
    TemporalResolution,
    Timeline,
    Timepoint,
    Topic,
    ValueSignal,
    is_retired,
    judge_is_unused,
    reinstated,
    retired,
    retired_at,
)
from epimemer.mcp import tools
from epimemer.pipelines.segmentation.record import cut_record, recut_record
from epimemer.pipelines.timeline.functions import add_timepoint
from epimemer.pipelines.transfer import bundle_bytes, export_graph
from epimemer.storage.memory import InMemoryStorage
from epimemer.storage.protocol import (
    MAX_COUNTER,
    DeferralOverrides,
    MergeOverrides,
    PassagesCited,
    ReflectAttempt,
    TimelineConflict,
)
from epimemer.storage.sqlite_adapter import SQLiteStorage
from epimemer.storage.surrealdb_adapter import SurrealDBStorage
from tests.postgres_store import DSN_VARIABLE, clean_postgres_store


@pytest.fixture(params=["memory", "surrealdb", "sqlite", "postgres"])
async def store(request, tmp_path):
    """Yield each backend in turn, so every test in this module runs once per backend.

    Postgres is skipped unless `EPIMEMER_TEST_POSTGRES_DSN` names a database.
    """
    if request.param == "memory":
        # InMemoryStorage has no connect/close yet.
        yield InMemoryStorage()
    elif request.param == "surrealdb":
        s = SurrealDBStorage(url="mem://")
        await s.connect()
        yield s
        await s.close()
    elif request.param == "sqlite":
        s = SQLiteStorage(tmp_path / "graphs")
        await s.connect()
        yield s
        await s.close()
    else:
        async with clean_postgres_store() as s:
            yield s


class TestStoreIsUpsert:
    """`store_*` is upsert-by-id: a re-store updates in place, never duplicates
    and never silently no-ops."""

    async def test_store_node_twice_updates_in_place(self, store):
        topic = Topic(content="hello", source_id="s1")
        await store.store_node(topic)

        topic.value.confidence = 0.123
        await store.store_node(topic)

        got = await store.get_node(topic.id)
        assert got is not None
        assert got.value.confidence == pytest.approx(0.123)

        # ...and exactly one row, not two.
        rows = await store.query_nodes()
        assert [n.id for n in rows] == [topic.id]

    async def test_store_node_twice_updates_content(self, store):
        topic = Topic(content="original", source_id="s1")
        await store.store_node(topic)

        topic.content = "revised"
        await store.store_node(topic)

        got = await store.get_node(topic.id)
        assert got is not None
        assert got.content == "revised"

    async def test_store_timeline_twice_updates_timepoints(self, store):
        timeline = Timeline(name="tl")
        await store.store_timeline(timeline)

        stored = await store.get_timeline(timeline.id)
        updated, _ = add_timepoint(stored, start=datetime(2024, 1, 1, tzinfo=UTC))
        await store.store_timeline(updated)

        got = await store.get_timeline(timeline.id)
        assert got is not None
        assert len(got.timepoints) == 1

    async def test_store_timeline_accumulates_timepoints(self, store):
        timeline = Timeline(name="tl")
        await store.store_timeline(timeline)

        for day in (1, 2, 3):
            current = await store.get_timeline(timeline.id)
            current, _ = add_timepoint(current, start=datetime(2024, 1, day, tzinfo=UTC))
            await store.store_timeline(current)

        got = await store.get_timeline(timeline.id)
        assert got is not None
        assert len(got.timepoints) == 3

    async def test_store_document_twice_updates_in_place(self, store):
        doc = RawDocument(content="first")
        await store.store_document(doc)

        doc.content = "second"
        await store.store_document(doc)

        got = await store.get_document(doc.id)
        assert got is not None
        assert got.content == "second"

    async def test_store_metacontext_twice_updates_in_place(self, store):
        mc = Metacontext(content="metacontext")
        await store.store_metacontext(mc)

        mc.description = "now described"
        await store.store_metacontext(mc)

        got = await store.get_metacontext(mc.id)
        assert got is not None
        assert got.description == "now described"

    async def test_store_embedding_twice_updates_in_place(self, store):
        emb = EmbeddingRecord(item_id="item1", model_id="m", vector=[0.1, 0.2, 0.3])
        await store.store_embedding(emb)

        emb.vector = [0.9, 0.8, 0.7]
        await store.store_embedding(emb)

        got = await store.get_embeddings_for_item("item1")
        assert len(got) == 1
        assert got[0].vector == pytest.approx([0.9, 0.8, 0.7])


PAYLOADS = {
    "unicode": "café → 日本語 🙂 naïve",
    "empty": "",
    "quotes": "he said \"hi\" and 'bye'",
    "backtick_dollar": "a `backtick` and $dollar",
    "whitespace": "line1\nline2\ttab",
    "brackets": "{curly} [square] <angle>",
    "surrealql": "SELECT * FROM node; -- DROP",
}


class TestPayloadFidelity:
    """Content must survive the round trip byte-for-byte on every backend.

    SurrealDB reaches its store through query serialization, so characters that
    are syntax to SurrealQL — backticks, `$`, quotes, semicolons — take a path
    that plain dict assignment never exercises.
    """

    @pytest.mark.parametrize("content", PAYLOADS.values(), ids=list(PAYLOADS))
    async def test_node_content_round_trips(self, store, content):
        topic = Topic(content=content, source_id="s1")
        await store.store_node(topic)

        got = await store.get_node(topic.id)
        assert got is not None
        assert got.content == content

    async def test_optional_field_stays_none(self, store):
        """A nullable field set to None reads back as None.

        Passes on SurrealDB for a non-obvious reason: the key is not stored at
        all (a NONE value is omitted from the row), and Pydantic refills the
        declared `= None` default on read. It therefore only holds while every
        nullable field defaults to None — a field declared
        `x: str | None = "unknown"` would read back "unknown" here.
        """
        topic = Topic(content="no source", source_id=None)
        await store.store_node(topic)

        got = await store.get_node(topic.id)
        assert got is not None
        assert got.source_id is None

    async def test_value_signal_importance_round_trips(self, store):
        """A judged `importance` survives the round trip on every backend.

        Serialization is the plausible divergence: `importance` is a new field
        on a nested model, and a backend that reconstructs `ValueSignal` from
        its own row shape would silently hand back the default instead.
        """
        topic = Topic(
            content="important",
            source_id="s1",
            value=ValueSignal(importance=0.87, confidence=0.31),
        )
        await store.store_node(topic)

        got = await store.get_node(topic.id)
        assert got is not None
        assert got.value.importance == pytest.approx(0.87)
        assert got.value.confidence == pytest.approx(0.31)

    async def test_value_signal_importance_defaults_for_older_rows(self, store):
        """A row written before the field existed reads back at the default.

        Simulated by storing a node whose value payload omits `importance`
        entirely — the "no retroactive repair" carry-over means old graphs must
        keep working rather than be migrated.
        """
        topic = Topic(content="legacy", source_id="s1")
        payload = topic.model_dump(mode="json")
        payload["value"].pop("importance", None)
        await store.store_node(Topic.model_validate(payload))

        got = await store.get_node(topic.id)
        assert got is not None
        assert got.value.importance == pytest.approx(0.5)

    async def test_a_topic_description_round_trips(self, store):
        """A topic's prose survives the round trip on every backend.

        `description` sits beside `content` and carries the same kinds of
        characters, so it takes the same serialization path and can fail the
        same ways. It is asserted separately because it is the newer field and
        the one a backend would forget.
        """
        topic = Topic(
            content="reflect",
            description="The consolidation sweep, and the tool that runs it.",
            source_id="s1",
        )
        await store.store_node(topic)

        got = await store.get_node(topic.id)
        assert got is not None
        assert got.description == "The consolidation sweep, and the tool that runs it."
        assert got.content == "reflect"

    async def test_an_undescribed_topic_reads_back_undescribed(self, store):
        """Empty is the state every topic is in, and it has to survive the trip.

        Undescribed is a real answer rather than a missing value, and a backend
        that turned the empty string into a null would hand back something a
        caller has to test for separately.
        """
        topic = Topic(content="no prose yet", source_id="s1")
        await store.store_node(topic)

        got = await store.get_node(topic.id)
        assert got is not None
        assert got.description == ""

    async def test_a_review_time_round_trips(self, store):
        """When the description was last stood behind is what reflect measures
        change from, so a backend that rounded or dropped it would re-nominate
        every described topic on every run."""
        reviewed_at = datetime(2026, 9, 11, 14, 32, 5, 123456, tzinfo=UTC)
        topic = Topic(
            content="reflect",
            description="The consolidation sweep.",
            description_reviewed_at=reviewed_at,
            source_id="s1",
        )
        await store.store_node(topic)

        got = await store.get_node(topic.id)
        assert got is not None
        assert got.description_reviewed_at == reviewed_at

    async def test_a_topic_written_before_the_field_existed_reads_back_unreviewed(self, store):
        """No migration and no schema step: a row with no such key reads `None`,
        which is the never-reviewed case the length ratio still covers."""
        topic = Topic(content="an older topic", source_id="s1")
        await store.store_node(topic)

        got = await store.get_node(topic.id)
        assert got is not None
        assert got.description_reviewed_at is None

    async def test_an_unrated_confidence_round_trips_as_absent(self, store):
        """The confidence prior: absence has to survive the trip, or the field is 0.5 again.

        `confidence` is the one value field where "nobody rated this" is a
        distinct state, and it is expressed by the key being missing. A backend
        that writes `None` as a stored null, or refills the old 0.5 default on
        read, turns the distinction back into the number it replaced.
        """
        topic = Topic(content="unrated", source_id="s1")
        assert topic.value.confidence is None
        await store.store_node(topic)

        got = await store.get_node(topic.id)
        assert got is not None
        assert got.value.confidence is None

    async def test_a_deliberate_middling_confidence_is_not_absence(self, store):
        """The other half: a rated 0.5 must not come back as unrated."""
        topic = Topic(
            content="considered, and middling",
            source_id="s1",
            value=ValueSignal(confidence=0.5),
        )
        await store.store_node(topic)

        got = await store.get_node(topic.id)
        assert got is not None
        assert got.value.confidence == pytest.approx(0.5)

    async def test_nested_metadata_round_trips(self, store):
        metadata = {"k": "v", "nested": {"a": [1, 2]}, "empty": {}}
        topic = Topic(content="meta", source_id="s1", metadata=metadata)
        await store.store_node(topic)

        got = await store.get_node(topic.id)
        assert got is not None
        assert got.metadata == metadata

    async def test_none_valued_metadata_key_is_dropped(self, store):
        """Every backend drops a None-valued metadata key — the same way.

        SurrealDB cannot store one (the driver encodes `None` as `NONE`, which
        stores no key), so rather than let the backends disagree, all of them
        normalize to absence on write. This asserts the *agreement*, which is
        what makes the backends interchangeable; that it drops rather than
        keeps is the documented trade.
        """
        topic = Topic(content="meta", source_id="s1", metadata={"note": None, "keep": 1})
        await store.store_node(topic)

        got = await store.get_node(topic.id)
        assert got is not None
        assert got.metadata == {"keep": 1}

    async def test_none_dropped_from_nested_metadata(self, store):
        topic = Topic(content="meta", source_id="s1", metadata={"outer": {"note": None, "keep": 1}})
        await store.store_node(topic)

        got = await store.get_node(topic.id)
        assert got is not None
        assert got.metadata == {"outer": {"keep": 1}}

    async def test_none_dropped_from_a_dict_inside_a_nested_model(self, store):
        """A timepoint's `metadata` is a dict inside a model inside the record.
        SurrealDB drops a None-valued key at any depth, so every backend drops
        it there too, and keeps a None that is a list element."""
        timepoint = Timepoint(
            start=datetime(2024, 1, 1, tzinfo=UTC),
            metadata={"note": None, "nested": {"gone": None, "kept": [1, None, "x"]}},
        )
        timeline = Timeline(name="tl", timepoints=[timepoint])
        await store.store_timeline(timeline)

        got = await store.get_timeline(timeline.id)
        assert got is not None
        assert got.timepoints[0].metadata == {"nested": {"kept": [1, None, "x"]}}
        assert timepoint.metadata["nested"] == {"gone": None, "kept": [1, None, "x"]}

    async def test_none_preserved_inside_metadata_list(self, store):
        """A None *element* survives — dropping it would shift every index."""
        topic = Topic(content="meta", source_id="s1", metadata={"xs": [1, None, 2]})
        await store.store_node(topic)

        got = await store.get_node(topic.id)
        assert got is not None
        assert got.metadata == {"xs": [1, None, 2]}

    async def test_storing_does_not_mutate_the_caller_object(self, store):
        """Normalizing must not reach back into the object the caller passed."""
        metadata = {"note": None, "keep": 1}
        topic = Topic(content="meta", source_id="s1", metadata=metadata)
        await store.store_node(topic)

        assert topic.metadata == {"note": None, "keep": 1}
        assert metadata == {"note": None, "keep": 1}

    async def test_float_precision_preserved(self, store):
        vector = [0.1234567890123456, -1e-12, 3.0, 0.0]
        emb = EmbeddingRecord(item_id="item1", model_id="m", vector=vector)
        await store.store_embedding(emb)

        got = await store.get_embeddings_for_item("item1")
        assert got[0].vector == vector

    async def test_an_integer_wider_than_64_bits_is_kept_exactly_or_refused(self, store):
        """Memory, SQLite and Postgres keep any Python integer exactly. SurrealDB
        holds an integer in 64 bits, so it refuses a wider one rather than store
        a different number, and nothing is stored."""
        wide = 2**63 + 1
        topic = Topic(content="wide", source_id="s1", metadata={"n": wide})

        if isinstance(store, SurrealDBStorage):
            with pytest.raises(ValueError, match=rf"metadata\.n is {wide}"):
                await store.store_node(topic)
            assert await store.get_node(topic.id) is None
            return

        await store.store_node(topic)
        got = await store.get_node(topic.id)
        assert got is not None
        assert got.metadata == {"n": wide}


class TestValidityRoundTrips:
    """Validity is a list of nested models on an edge — the shape most likely to
    diverge between a backend that keeps objects and one that serializes them.

    The endpoint union is the specific risk: it round-trips through a
    discriminator, and a backend that lost the key would hand back a different
    endpoint state — turning *we do not know when this started* into *it has no
    start*, which is the one distinction the whole type exists to keep.
    """

    def _leningrad(self) -> list[ValidityInterval]:
        return [
            ValidityInterval(
                start=UnknownInstant(),
                end=PreciseInstant(at=datetime(1991, 9, 6, tzinfo=UTC)),
                witnessed_at=PreciseInstant(at=datetime(1970, 1, 1, tzinfo=UTC)),
                basis=IntervalBasis.INFERRED,
            ),
            ValidityInterval(
                start=NamedInstant(label="during the Renaissance"),
                end=UnboundedInstant(),
                timeline_id="in-universe",
                basis=IntervalBasis.STATED,
            ),
        ]

    async def test_an_edges_intervals_survive_the_round_trip(self, store):
        edge = NodeEdge(
            src_id="fact-1",
            dst_id="doc-1",
            type=EdgeType.SOURCED_FROM,
            validity=self._leningrad(),
        )
        await store.store_edge(edge)

        got = await store.get_edges_from("fact-1")
        assert len(got) == 1
        assert got[0].validity == self._leningrad()

    async def test_the_endpoint_states_stay_distinct(self, store):
        """`unknown` must not read back as `unbounded`, or the reverse."""
        edge = NodeEdge(
            src_id="fact-2",
            dst_id="doc-1",
            type=EdgeType.SOURCED_FROM,
            validity=self._leningrad(),
        )
        await store.store_edge(edge)

        first, second = (await store.get_edges_from("fact-2"))[0].validity
        assert isinstance(first.start, UnknownInstant)
        assert isinstance(second.end, UnboundedInstant)
        assert isinstance(second.start, NamedInstant)
        assert second.start.label == "during the Renaissance"

    async def test_an_edge_written_before_the_field_existed_reads_back_empty(self, store):
        """Absence is the overwhelming case, and must not become a null."""
        edge = NodeEdge(src_id="fact-3", dst_id="doc-1", type=EdgeType.SOURCED_FROM)
        await store.store_edge(edge)

        got = await store.get_edges_from("fact-3")
        assert got[0].validity == []

    async def test_a_documents_publication_date_survives_the_round_trip(self, store):
        doc = RawDocument(
            content="a 1970 memoir",
            published_at=PreciseInstant(at=datetime(1970, 6, 1, tzinfo=UTC)),
        )
        await store.store_document(doc)

        got = await store.get_document(doc.id)
        assert got is not None
        assert got.published_at == doc.published_at
        assert got.created_at != got.published_at.at

    async def test_an_undated_document_reads_back_undated(self, store):
        doc = RawDocument(content="undated")
        await store.store_document(doc)

        got = await store.get_document(doc.id)
        assert got is not None
        assert got.published_at is None


HOSTILE_GRAPH_NAMES = [
    "pwn`; REMOVE DATABASE `victim",
    "a;b",
    "x`; REMOVE NAMESPACE epimemer; --",
    "has space",
    "",
    "z" * 65,
]


class TestVectorSearchStatusFilter:
    """Which nodes may be nominated is the caller's to say, and the default is
    the guard this method used to enforce by construction.

    The whole of recurrence hangs off this parameter: until a historical twin
    could be nominated, nobody was ever asked whether a claim had come back, and
    ingest wrote a second node saying what the first one said.
    """

    async def _graph(self, store) -> dict[NodeStatus, Fact]:
        by_status = {}
        for status in (NodeStatus.ACTIVE, NodeStatus.HISTORICAL, NodeStatus.CORRECTED):
            fact = Fact(content=f"a claim, {status.value}", source_id="s1", status=status)
            await store.store_node(fact)
            await store.store_embedding(
                EmbeddingRecord(
                    item_id=fact.id,
                    model_id="m",
                    vector=[1.0, 0.0, 0.0],
                )
            )
            by_status[status] = fact
        return by_status

    async def test_the_default_returns_only_active_nodes(self, store):
        facts = await self._graph(store)

        hits = await store.vector_search([1.0, 0.0, 0.0], "m", k=10)

        assert [i for i, _ in hits] == [facts[NodeStatus.ACTIVE].id]

    async def test_asking_for_historical_nominates_the_twin(self, store):
        facts = await self._graph(store)

        hits = await store.vector_search(
            [1.0, 0.0, 0.0],
            "m",
            k=10,
            statuses=frozenset({NodeStatus.ACTIVE, NodeStatus.HISTORICAL}),
        )

        assert {i for i, _ in hits} == {
            facts[NodeStatus.ACTIVE].id,
            facts[NodeStatus.HISTORICAL].id,
        }

    async def test_a_corrected_claim_stays_out_unless_named(self, store):
        """A claim concluded *wrong* has no route back, so nominating it would
        invite a verdict nothing can record."""
        facts = await self._graph(store)

        hits = await store.vector_search(
            [1.0, 0.0, 0.0],
            "m",
            k=10,
            statuses=frozenset({NodeStatus.ACTIVE, NodeStatus.HISTORICAL}),
        )

        assert facts[NodeStatus.CORRECTED].id not in {i for i, _ in hits}

    async def test_an_empty_status_set_returns_nothing(self, store):
        await self._graph(store)

        assert await store.vector_search([1.0, 0.0, 0.0], "m", k=10, statuses=frozenset()) == []

    async def test_k_counts_results_not_rows_examined(self, store):
        """The filter runs before the truncation, on every backend.

        A backend that truncated first would return fewer than `k` usable hits
        whenever a retired node ranked above an active one — which is exactly
        the graph shape recurrence creates.
        """
        for i in range(6):
            fact = Fact(
                content=f"claim {i}",
                source_id="s1",
                status=NodeStatus.CORRECTED if i < 4 else NodeStatus.ACTIVE,
            )
            await store.store_node(fact)
            await store.store_embedding(
                EmbeddingRecord(
                    item_id=fact.id,
                    model_id="m",
                    vector=[1.0, 0.0, 0.0],
                )
            )

        hits = await store.vector_search([1.0, 0.0, 0.0], "m", k=2)

        assert len(hits) == 2


class TestStatusFlipCanCarryAnEdge:
    """Reactivation writes the flip and its provenance together.

    A node back to ACTIVE with no edge recording *why* is an assertion the graph
    makes and cannot attribute, and two transactions can leave exactly that
    state behind.
    """

    async def test_the_edge_lands_with_the_flip(self, store):
        fact = Fact(content="Labour is in government", source_id="s1", status=NodeStatus.HISTORICAL)
        await store.store_node(fact)

        await store.set_node_status_tx(
            [fact],
            status=NodeStatus.ACTIVE,
            at=datetime.now(UTC),
            edges=[
                NodeEdge(
                    src_id=fact.id,
                    dst_id="doc-2026",
                    type=EdgeType.SOURCED_FROM,
                    validity=[
                        ValidityInterval(
                            start=PreciseInstant(at=datetime(2024, 7, 5, tzinfo=UTC)),
                            basis=IntervalBasis.STATED,
                        )
                    ],
                )
            ],
        )

        back = await store.get_node(fact.id)
        assert back.status is NodeStatus.ACTIVE
        edges = await store.get_edges_from(fact.id, edge_type=EdgeType.SOURCED_FROM)
        assert len(edges) == 1
        assert edges[0].validity[0].start.at.year == 2024

    async def test_a_flip_without_edges_creates_nothing(self, store):
        """Every other caller passes none, and archival's guarantee is unchanged."""
        fact = Fact(content="trivial", source_id="s1", status=NodeStatus.ARCHIVED)
        await store.store_node(fact)

        await store.set_node_status_tx(
            [fact],
            status=NodeStatus.ACTIVE,
            at=datetime.now(UTC),
        )

        assert await store.get_edges_from(fact.id) == []


class TestGraphNameValidation:
    """Backends must agree on what a legal graph name is, so a name accepted by
    one is not a name the other would interpolate into SurrealQL."""

    @pytest.mark.parametrize("name", HOSTILE_GRAPH_NAMES)
    async def test_switch_database_rejects_illegal_name(self, store, name):
        with pytest.raises(ValueError):
            await store.switch_database(name)

    @pytest.mark.parametrize("name", HOSTILE_GRAPH_NAMES)
    async def test_delete_database_rejects_illegal_name(self, store, name):
        with pytest.raises(ValueError):
            await store.delete_database(name)

    @pytest.mark.parametrize("name", ["default", "my_graph", "my-graph", "g1", "A" * 64])
    async def test_legal_names_accepted(self, store, name):
        await store.switch_database(name)
        assert store.current_database == name


class TestTimelineReferenceTime:
    """A timeline's `reference_time` is its "now" — and it must survive storage.

    Unset is a distinct state from "set to the moment it was created": a real
    timeline follows the wall clock, and storing a timestamp at creation would
    silently freeze its present at whenever it was first written.
    """

    async def test_reference_time_round_trips(self, store):
        when = datetime(1897, 5, 26, tzinfo=UTC)
        timeline = Timeline(name="Dracula", reference_time=when)
        await store.store_timeline(timeline)

        got = await store.get_timeline(timeline.id)
        assert got is not None
        assert got.reference_time == when

    async def test_reference_time_defaults_to_unset(self, store):
        timeline = Timeline(name="real world")
        await store.store_timeline(timeline)

        got = await store.get_timeline(timeline.id)
        assert got is not None
        assert got.reference_time is None

    async def test_reference_time_can_be_cleared(self, store):
        timeline = Timeline(
            name="was fictional",
            reference_time=datetime(1897, 5, 26, tzinfo=UTC),
        )
        await store.store_timeline(timeline)
        stored = await store.get_timeline(timeline.id)

        await store.store_timeline(stored.model_copy(update={"reference_time": None}))

        got = await store.get_timeline(timeline.id)
        assert got is not None
        assert got.reference_time is None


class TestTimepointKindSurvivesStorage:
    """`kind` is derived, so what has to survive storage is the fields it is
    derived from. The stored row must not gain a `kind` of its own, or a row
    written by an older server would come back disagreeing with its dates."""

    async def test_all_three_kinds_round_trip(self, store):
        timeline = Timeline(
            name="the revolution",
            timepoints=[
                Timepoint(id="tp-1", start=datetime(1789, 7, 14, tzinfo=UTC)),
                Timepoint(
                    id="tp-2",
                    start=datetime(1793, 9, 5, tzinfo=UTC),
                    end=datetime(1794, 7, 28, tzinfo=UTC),
                    label="the Terror",
                ),
                Timepoint(id="tp-3", label="long afterwards"),
            ],
        )
        await store.store_timeline(timeline)

        got = await store.get_timeline(timeline.id)
        assert got is not None
        assert [tp.kind for tp in got.timepoints] == ["instant", "interval", "vague"]

    async def test_the_stored_form_carries_no_kind(self, store):
        timeline = Timeline(
            name="the revolution",
            timepoints=[Timepoint(id="tp-1", start=datetime(1789, 7, 14, tzinfo=UTC))],
        )
        await store.store_timeline(timeline)

        got = await store.get_timeline(timeline.id)
        assert "kind" not in got.timepoints[0].model_dump(mode="json")

    async def test_a_timepoint_added_through_the_tools_keeps_its_kind(self, store):
        created, _ = await tools.create_timeline("tl", store)
        timeline_id = created["timeline_id"]
        await tools.add_timeline_timepoint(
            timeline_id,
            store,
            start=datetime(1793, 9, 5, tzinfo=UTC),
            end=datetime(1794, 7, 28, tzinfo=UTC),
        )

        queried, _ = await tools.query_timeline(timeline_id, store)
        assert [tp["kind"] for tp in queried["timepoints"]] == ["interval"]


class TestTimelineToolsPersist:
    """`add_timeline_timepoint` re-stores the whole timeline, so an insert-only
    backend drops every timepoint after the first — and `create_timelink` then
    cannot find the timepoint."""

    async def test_add_timepoint_persists_on_storage(self, store):
        created, _ = await tools.create_timeline("tl", store)
        timeline_id = created["timeline_id"]

        first, _ = await tools.add_timeline_timepoint(
            timeline_id, store, start=datetime(2024, 1, 1, tzinfo=UTC)
        )
        second, _ = await tools.add_timeline_timepoint(
            timeline_id, store, start=datetime(2024, 6, 1, tzinfo=UTC)
        )

        assert second["timepoints_count"] == 2

        # `timepoints_count` is computed from the in-memory object, so it reads
        # correctly even when the write was dropped. Re-reading through
        # `query_timeline` is what actually catches the data loss.
        queried, _ = await tools.query_timeline(
            timeline_id,
            store,
            range_start=datetime(2023, 1, 1, tzinfo=UTC),
            range_end=datetime(2025, 1, 1, tzinfo=UTC),
        )
        returned_ids = {tp["id"] for tp in queried["timepoints"]}
        assert returned_ids == {first["timepoint_id"], second["timepoint_id"]}


class TestOrderingSurvivesStorage:
    """The constraints and the disagreements ride in the timeline record.

    Nothing about them is a separate table, so what has to be true is that a
    whole-record write carries them and a read gives them back unchanged. A
    backend that dropped a list would lose what the sources said about the order
    with nothing to say it had.
    """

    def _timeline(self):
        contradiction = TemporalContradiction(
            id="tc-1",
            kind="cycle",
            edges=[
                OrderingEdge(earlier_id="fire", later_id="flood", constraint_id="c-1"),
                OrderingEdge(earlier_id="flood", later_id="fire", constraint_id="c-2"),
            ],
            constraint_ids=["c-1", "c-2"],
            sources=["doc-1", "doc-2"],
            found_at=datetime(2026, 9, 17, tzinfo=UTC),
            resolutions=[
                TemporalResolution(
                    verdict="hold",
                    because="nothing on hand settles it",
                    judged_by=JudgeRef(agent_id="archivist", digest="d1"),
                    at=datetime(2026, 9, 17, tzinfo=UTC),
                )
            ],
            held=True,
        )
        return Timeline(
            id="tl-order",
            name="the parish",
            timepoints=[
                Timepoint(id="fire", label="the fire"),
                Timepoint(id="flood", label="the flood", split_from="fire"),
                Timepoint(id="storm", label="the storm", merged_into="fire"),
            ],
            constraints=[
                OrderingConstraint(
                    id="c-1",
                    earlier_id="fire",
                    later_id="flood",
                    source_id="doc-1",
                    basis=IntervalBasis.STATED,
                    because="the chronicle says so in words",
                    judged_by=JudgeRef(agent_id="archivist", digest="d1"),
                    asserted_at=datetime(2026, 9, 17, tzinfo=UTC),
                ),
                OrderingConstraint(
                    id="c-2",
                    earlier_id="flood",
                    later_id="fire",
                    source_id="doc-2",
                    basis=IntervalBasis.INFERRED,
                    retired=ConstraintRetirement(
                        because="the second source narrates rather than orders",
                        judged_by=JudgeRef(agent_id="archivist", digest="d1"),
                        at=datetime(2026, 9, 17, tzinfo=UTC),
                        contradiction_id="tc-1",
                        superseded_by="c-3",
                    ),
                ),
            ],
            temporal_contradictions=[contradiction],
        )

    async def test_constraints_and_contradictions_round_trip(self, store):
        written = self._timeline()
        await store.store_timeline(written)

        got = await store.get_timeline("tl-order")
        assert got is not None
        # The one field the store sets: this is the record's first write.
        first_write = written.model_copy(update={"version": 1})
        assert got.model_dump(mode="json") == first_write.model_dump(mode="json")

    async def test_the_derived_state_reads_back_the_same(self, store):
        await store.store_timeline(self._timeline())

        got = await store.get_timeline("tl-order")
        assert got.temporal_contradictions[0].is_open is True
        assert got.temporal_contradictions[0].resolution is None
        assert got.temporal_contradictions[0].held is True
        assert got.constraints[1].retired.superseded_by == "c-3"
        assert [tp.split_from for tp in got.timepoints] == [None, "fire", None]
        assert [tp.merged_into for tp in got.timepoints] == [None, None, "fire"]

    async def test_an_existing_record_reads_back_with_the_lists_empty(self, store):
        """A timeline written before any of this existed must still load."""
        await store.store_timeline(Timeline(id="tl-old", name="written earlier"))

        got = await store.get_timeline("tl-old")
        assert got.constraints == []
        assert got.temporal_contradictions == []

    async def test_write_batch_tx_carries_them_and_rolls_them_back(self, store):
        await store.store_timeline(Timeline(id="tl-order", name="the parish"))

        def boom_embeddings():
            raise RuntimeError("injected failure")
            yield  # pragma: no cover - generator body, never reached

        # Written over the record just stored, so it carries that record's version.
        rewritten = self._timeline().model_copy(update={"version": 1})
        with pytest.raises(RuntimeError, match="injected failure"):
            await store.write_batch_tx(timelines=[rewritten], embeddings=boom_embeddings())
        rolled_back = await store.get_timeline("tl-order")
        assert rolled_back.constraints == []
        assert rolled_back.version == 1

        await store.write_batch_tx(timelines=[rewritten])
        committed = await store.get_timeline("tl-order")
        assert [c.id for c in committed.constraints] == ["c-1", "c-2"]
        assert [c.id for c in committed.temporal_contradictions] == ["tc-1"]


class TestWriteTimelineTx:
    """The sixth transaction boundary: one timeline decision, however many
    writes it takes.

    A split or a merge used to store the timeline and then upsert each moved
    `TIMELINK` in separate calls, so a failure between them left the record
    saying the fact had moved while the link still pointed at the old date.
    """

    def _moved(self, timeline_id: str):
        original = NodeEdge(
            id="link-old",
            src_id="fact-1",
            dst_id=timeline_id,
            type=EdgeType.TIMELINK,
            metadata={"timepoint_id": "fire"},
        )
        replacement = NodeEdge(
            id="link-new",
            src_id="fact-1",
            dst_id=timeline_id,
            type=EdgeType.TIMELINK,
            metadata={"timepoint_id": "fire-2"},
        )
        retired = original.model_copy(
            update={
                "retired_at": datetime(2026, 9, 17, tzinfo=UTC),
                "retired_by": JudgeRef(agent_id="archivist", digest="d1"),
                "superseded_by": replacement.id,
            }
        )
        return original, replacement, retired

    async def test_the_timeline_and_its_moved_links_land_together(self, store):
        await store.store_timeline(Timeline(id="tl-split", name="the parish"))
        timeline = await store.get_timeline("tl-split")
        original, replacement, retired = self._moved(timeline.id)
        await store.store_edge(original)

        await store.write_timeline_tx(
            timeline.model_copy(update={"timepoints": [Timepoint(id="fire-2", label="the fire")]}),
            kind=DecisionKind.TEMPORAL_VERDICT,
            retired_edges=[retired],
            new_edges=[replacement],
            counts={"points": 1},
            judge=JudgeRef(agent_id="archivist", digest="d1"),
        )

        got = await store.get_timeline("tl-split")
        assert [tp.id for tp in got.timepoints] == ["fire-2"]
        links = {edge.id: edge for edge in await store.get_edges_from("fact-1")}
        assert links["link-old"].retired_at is not None
        assert links["link-old"].superseded_by == "link-new"
        assert links["link-new"].metadata["timepoint_id"] == "fire-2"

    async def test_a_timeline_with_no_links_to_move_is_the_ordinary_case(self, store):
        """Four of the six decisions touch no edge at all."""
        await store.store_timeline(Timeline(id="tl-rule", name="the parish"))

        await store.write_timeline_tx(
            Timeline(id="tl-rule", name="the parish", description="revised", version=1),
            kind=DecisionKind.RECURRENCE,
        )

        got = await store.get_timeline("tl-rule")
        assert got.description == "revised"


class TestTimelineVersion:
    """A timeline write lands only on the version it was read at.

    A timeline is one record rewritten whole, so two writers that both read it
    and both write it back would otherwise leave only the second one's change,
    and what goes missing is a recorded assertion: a constraint a source stated,
    a verdict a judge gave. Every backend refuses the second write with the
    same exception and leaves the record as the first one wrote it.
    """

    async def test_a_new_timeline_is_stored_at_version_one(self, store):
        written = Timeline(id="tl-v", name="the parish")
        await store.store_timeline(written)

        assert (await store.get_timeline("tl-v")).version == 1
        # The argument is the caller's, and is left as it was.
        assert written.version == 0

    async def test_a_write_from_the_current_version_advances_it(self, store):
        await store.store_timeline(Timeline(id="tl-v", name="the parish"))
        current = await store.get_timeline("tl-v")

        await store.store_timeline(current.model_copy(update={"description": "revised"}))

        got = await store.get_timeline("tl-v")
        assert (got.version, got.description) == (2, "revised")

    async def test_a_stale_write_is_refused_and_changes_nothing(self, store):
        await store.store_timeline(Timeline(id="tl-v", name="the parish"))
        read_by_both = await store.get_timeline("tl-v")
        await store.store_timeline(read_by_both.model_copy(update={"description": "first"}))

        with pytest.raises(TimelineConflict) as refused:
            await store.store_timeline(read_by_both.model_copy(update={"description": "second"}))

        assert (refused.value.timeline_id, refused.value.expected, refused.value.found) == (
            "tl-v",
            1,
            2,
        )
        got = await store.get_timeline("tl-v")
        assert (got.version, got.description) == (2, "first")

    async def test_a_new_timeline_is_refused_over_a_record_already_there(self, store):
        """Version 0 means never stored, so it cannot replace a record that was."""
        await store.store_timeline(Timeline(id="tl-v", name="first"))

        with pytest.raises(TimelineConflict) as refused:
            await store.store_timeline(Timeline(id="tl-v", name="second"))

        assert (refused.value.expected, refused.value.found) == (0, 1)
        assert (await store.get_timeline("tl-v")).name == "first"

    async def test_a_version_with_no_record_behind_it_is_refused(self, store):
        with pytest.raises(TimelineConflict) as refused:
            await store.store_timeline(Timeline(id="tl-v", name="the parish", version=3))

        assert (refused.value.expected, refused.value.found) == (3, None)
        assert await store.get_timeline("tl-v") is None

    async def test_write_timeline_tx_rolls_back_whole_on_a_stale_timeline(self, store):
        await store.store_timeline(Timeline(id="tl-v", name="the parish"))
        read_by_both = await store.get_timeline("tl-v")
        await store.store_timeline(read_by_both.model_copy(update={"description": "first"}))
        link = NodeEdge(
            id="link-v",
            src_id="fact-1",
            dst_id="tl-v",
            type=EdgeType.TIMELINK,
            metadata={"timepoint_id": "fire"},
        )

        with pytest.raises(TimelineConflict):
            await store.write_timeline_tx(
                read_by_both.model_copy(
                    update={"timepoints": [Timepoint(id="fire", label="the fire")]}
                ),
                kind=DecisionKind.TEMPORAL_VERDICT,
                new_edges=[link],
            )

        got = await store.get_timeline("tl-v")
        assert (got.version, got.description, got.timepoints) == (2, "first", [])
        assert await store.get_edges_from("fact-1") == []

    async def test_write_timeline_tx_advances_the_version(self, store):
        await store.store_timeline(Timeline(id="tl-v", name="the parish"))
        current = await store.get_timeline("tl-v")

        await store.write_timeline_tx(
            current.model_copy(update={"description": "revised"}), kind=DecisionKind.RECURRENCE
        )

        assert (await store.get_timeline("tl-v")).version == 2

    async def test_write_batch_tx_rolls_back_whole_on_a_stale_timeline(self, store):
        await store.store_timeline(Timeline(id="tl-v", name="the parish"))
        read_by_both = await store.get_timeline("tl-v")
        await store.store_timeline(read_by_both.model_copy(update={"description": "first"}))
        node = Fact(id="f-v", content="the siege began", source_id="s1")
        link = NodeEdge(src_id="f-v", dst_id="tl-v", type=EdgeType.TIMELINK)

        with pytest.raises(TimelineConflict):
            await store.write_batch_tx(nodes=[node], edges=[link], timelines=[read_by_both])

        assert await store.get_node("f-v") is None
        assert await store.get_edges_from("f-v") == []
        assert (await store.get_timeline("tl-v")).description == "first"

    async def test_a_verbatim_write_keeps_the_version_it_was_given(self, store):
        """A restored timeline is the record that was exported, version included,
        and the next ordinary write carries on from it."""
        await store.write_verbatim_tx(timelines=[Timeline(id="tl-v", name="restored", version=7)])

        restored = await store.get_timeline("tl-v")
        assert restored.version == 7

        await store.store_timeline(restored.model_copy(update={"description": "revised"}))
        assert (await store.get_timeline("tl-v")).version == 8

    async def test_a_record_at_version_zero_takes_a_write_at_version_zero(self, store):
        """What a record written before the field existed reads as, and what a
        bundle exported before it restores to."""
        await store.write_verbatim_tx(timelines=[Timeline(id="tl-v", name="older")])

        older = await store.get_timeline("tl-v")
        assert older.version == 0
        await store.store_timeline(older.model_copy(update={"description": "revised"}))

        assert (await store.get_timeline("tl-v")).version == 1


class TestRecurrenceSurvivesStorage:
    """The rules ride in the timeline record too, with both kinds of rule.

    A rule is a discriminated union, so what has to be true is that a periodic
    rule reads back as one and a calendar rule as the other: a backend that gave
    back either as a bare dictionary, or as the wrong half of the union, would
    turn "every seventh day" into a rule nothing can enumerate.
    """

    def _timeline(self):
        return Timeline(
            id="tl-recurrence",
            name="the parish",
            timepoints=[
                Timepoint(
                    id="the-1897-service",
                    start=datetime(1897, 5, 9, tzinfo=UTC),
                    end=datetime(1897, 5, 9, 1, tzinfo=UTC),
                    label="the service",
                    recurrence_id="weekly",
                    occurrence_start=datetime(1897, 5, 9, tzinfo=UTC),
                )
            ],
            recurrences=[
                Recurrence(
                    id="weekly",
                    label="the service",
                    rule=PeriodicRule(
                        anchor=datetime(1890, 1, 1, tzinfo=UTC), period=timedelta(days=7)
                    ),
                    duration=timedelta(hours=1),
                    bounds=RecurrenceBounds(start=datetime(1890, 1, 1, tzinfo=UTC)),
                    bound_changes=[
                        BoundChange(
                            ends_at=datetime(1990, 1, 1, tzinfo=UTC),
                            because="the register stops in 1990",
                            judged_by=JudgeRef(agent_id="archivist", digest="d1"),
                            at=datetime(2026, 9, 17, tzinfo=UTC),
                        )
                    ],
                    exceptions=[
                        RecurrenceException(
                            occurrence_start=datetime(1943, 1, 3, tzinfo=UTC),
                            kind="cancelled",
                            source_id="doc-2",
                            because="the register says it was called off",
                            judged_by=JudgeRef(agent_id="archivist", digest="d1"),
                            at=datetime(2026, 9, 17, tzinfo=UTC),
                        ),
                        RecurrenceException(
                            occurrence_start=datetime(1897, 5, 16, tzinfo=UTC),
                            kind="moved",
                            moved_to=datetime(1897, 5, 18, tzinfo=UTC),
                            source_id="doc-2",
                            at=datetime(2026, 9, 17, tzinfo=UTC),
                        ),
                    ],
                    source_id="doc-1",
                    judged_by=JudgeRef(agent_id="archivist", digest="d1"),
                    asserted_at=datetime(2026, 9, 17, tzinfo=UTC),
                ),
                Recurrence(
                    id="monthly",
                    label="the second Tuesday",
                    rule=CalendarRule(
                        rrule="DTSTART:19000101T000000Z\nRRULE:FREQ=MONTHLY;BYDAY=2TU"
                    ),
                    asserted_at=datetime(2026, 9, 17, tzinfo=UTC),
                ),
            ],
        )

    async def test_recurrences_round_trip(self, store):
        written = self._timeline()
        await store.store_timeline(written)

        got = await store.get_timeline("tl-recurrence")
        assert got is not None
        # The one field the store sets: this is the record's first write.
        first_write = written.model_copy(update={"version": 1})
        assert got.model_dump(mode="json") == first_write.model_dump(mode="json")

    async def test_each_rule_reads_back_as_its_own_kind(self, store):
        await store.store_timeline(self._timeline())

        got = await store.get_timeline("tl-recurrence")
        periodic, calendar = got.recurrences
        assert isinstance(periodic.rule, PeriodicRule)
        assert periodic.rule.period == timedelta(days=7)
        assert periodic.effective_end == datetime(1990, 1, 1, tzinfo=UTC)
        assert isinstance(calendar.rule, CalendarRule)
        assert [exception.kind for exception in periodic.exceptions] == ["cancelled", "moved"]
        assert periodic.exceptions[1].moved_to == datetime(1897, 5, 18, tzinfo=UTC)

    async def test_a_materialised_occurrence_keeps_its_identity(self, store):
        await store.store_timeline(self._timeline())

        got = await store.get_timeline("tl-recurrence")
        point = got.timepoints[0]
        assert point.recurrence_id == "weekly"
        assert point.occurrence_start == datetime(1897, 5, 9, tzinfo=UTC)
        assert point.kind == "interval"

    async def test_an_existing_record_reads_back_with_no_recurrences(self, store):
        """A timeline written before any of this existed must still load."""
        await store.store_timeline(Timeline(id="tl-older", name="written earlier"))

        got = await store.get_timeline("tl-older")
        assert got.recurrences == []

    async def test_write_batch_tx_carries_them_and_rolls_them_back(self, store):
        await store.store_timeline(Timeline(id="tl-recurrence", name="the parish"))

        def boom_embeddings():
            raise RuntimeError("injected failure")
            yield  # pragma: no cover - generator body, never reached

        # Written over the record just stored, so it carries that record's version.
        rewritten = self._timeline().model_copy(update={"version": 1})
        with pytest.raises(RuntimeError, match="injected failure"):
            await store.write_batch_tx(timelines=[rewritten], embeddings=boom_embeddings())
        rolled_back = await store.get_timeline("tl-recurrence")
        assert rolled_back.recurrences == []
        assert rolled_back.version == 1

        await store.write_batch_tx(timelines=[rewritten])
        committed = await store.get_timeline("tl-recurrence")
        assert [r.id for r in committed.recurrences] == ["weekly", "monthly"]


class TestEdgeRetirementSurvivesStorage:
    """An edge is never deleted, so retirement is a state it has to carry."""

    async def test_a_retired_edge_round_trips_with_who_and_when(self, store):
        at = datetime(2026, 9, 17, tzinfo=UTC)
        judge = JudgeRef(agent_id="archivist", digest="d1")
        edge = NodeEdge(
            src_id="fact-1",
            dst_id="tl-1",
            type=EdgeType.TIMELINK,
            metadata={"timepoint_id": "fire"},
            retired_at=at,
            retired_by=judge,
            superseded_by="edge-2",
        )
        await store.store_edge(edge)

        got = await store.get_edges_from("fact-1", edge_type=EdgeType.TIMELINK)
        assert len(got) == 1
        assert got[0].retired_at == at
        assert got[0].retired_by.agent_id == "archivist"
        assert got[0].superseded_by == "edge-2"

    async def test_a_live_edge_carries_none_of_it(self, store):
        edge = NodeEdge(src_id="fact-1", dst_id="tl-1", type=EdgeType.TIMELINK)
        await store.store_edge(edge)

        got = await store.get_edges_from("fact-1", edge_type=EdgeType.TIMELINK)
        assert got[0].retired_at is None
        assert got[0].retired_by is None
        assert got[0].superseded_by is None


class TestWriteBatchTxTimelines:
    """A `TIMELINK` edge is only meaningful if the timeline it names exists.

    Ingestion is atomic *because* everything goes through `write_batch_tx`. Once
    extraction proposes timepoints, a timeline written outside that batch means
    a mid-document failure can leave `TIMELINK` edges pointing at a timeline
    that was never stored — an edge to nothing, which the viz read path resolves
    to an empty row rather than an error, so it fails silently.

    Timelines are the one **upsert** in an otherwise insert-only batch: a
    timeline is a single record holding a list of timepoints, so appending a
    timepoint is a record replacement. There is no insert-shaped way to say it.
    """

    async def test_timeline_and_timelink_commit_together(self, store):
        node = Fact(content="the siege began", source_id="s1")
        timeline, point = add_timepoint(
            Timeline(name="Extracted"), start=datetime(1897, 5, 1, tzinfo=UTC)
        )
        link = NodeEdge(
            src_id=node.id,
            dst_id=timeline.id,
            type=EdgeType.TIMELINK,
            metadata={"timepoint_id": point.id},
        )

        await store.write_batch_tx(nodes=[node], edges=[link], timelines=[timeline])

        stored = await store.get_timeline(timeline.id)
        assert stored is not None
        assert [tp.id for tp in stored.timepoints] == [point.id]
        assert len(await store.get_edges_from(node.id, edge_type=EdgeType.TIMELINK)) == 1

    async def test_a_failed_batch_leaves_neither(self, store):
        node = Fact(content="the siege began", source_id="s1")
        timeline, point = add_timepoint(
            Timeline(name="Extracted"), start=datetime(1897, 5, 1, tzinfo=UTC)
        )
        link = NodeEdge(
            src_id=node.id,
            dst_id=timeline.id,
            type=EdgeType.TIMELINK,
            metadata={"timepoint_id": point.id},
        )

        def boom_embeddings():
            raise RuntimeError("injected failure")
            yield  # pragma: no cover - generator body, never reached

        with pytest.raises(RuntimeError, match="injected failure"):
            await store.write_batch_tx(
                nodes=[node],
                edges=[link],
                timelines=[timeline],
                embeddings=boom_embeddings(),
            )

        assert await store.get_timeline(timeline.id) is None
        assert await store.get_node(node.id) is None
        assert await store.get_edges_from(node.id) == []

    async def test_appending_to_an_existing_timeline_keeps_the_earlier_points(self, store):
        """The second document into a named timeline must not erase the first."""
        original, first = add_timepoint(
            Timeline(name="Extracted"), start=datetime(1897, 5, 1, tzinfo=UTC)
        )
        await store.store_timeline(original)

        stored = await store.get_timeline(original.id)
        appended, second = add_timepoint(stored, start=datetime(1897, 9, 1, tzinfo=UTC))
        await store.write_batch_tx(timelines=[appended])

        stored = await store.get_timeline(original.id)
        assert stored is not None
        assert [tp.id for tp in stored.timepoints] == [first.id, second.id]

    async def test_a_failed_batch_leaves_an_existing_timeline_as_it_was(self, store):
        """Rolling back an upsert means restoring the old row, not dropping it."""
        original, first = add_timepoint(
            Timeline(name="Extracted"), start=datetime(1897, 5, 1, tzinfo=UTC)
        )
        await store.store_timeline(original)

        stored = await store.get_timeline(original.id)
        appended, _ = add_timepoint(stored, start=datetime(1897, 9, 1, tzinfo=UTC))

        def boom_embeddings():
            raise RuntimeError("injected failure")
            yield  # pragma: no cover - generator body, never reached

        with pytest.raises(RuntimeError, match="injected failure"):
            await store.write_batch_tx(timelines=[appended], embeddings=boom_embeddings())

        stored = await store.get_timeline(original.id)
        assert stored is not None
        assert [tp.id for tp in stored.timepoints] == [first.id]


class TestVizListTimelines:
    """`viz_list_timelines` reads a named graph without disturbing the active
    connection — the hub asks one session for any of its graphs, so a read that
    switched the connection would leave the MCP session pointed elsewhere."""

    async def test_returns_timelines_with_their_timepoints(self, store):
        timeline, _ = add_timepoint(
            Timeline(name="History"), start=datetime(2024, 1, 1, tzinfo=UTC)
        )
        await store.store_timeline(timeline)

        listed = await store.viz_list_timelines(store.current_database)

        assert [t.name for t in listed] == ["History"]
        assert len(listed[0].timepoints) == 1

    async def test_reads_another_graph_without_switching_the_active_one(self, store):
        # The backends disagree on what their starting graph is called
        # ("default" vs "main"), so ask rather than assume.
        home = store.current_database
        await store.store_timeline(Timeline(name="At home"))
        await store.switch_database("other")
        await store.store_timeline(Timeline(name="In other"))
        await store.switch_database(home)

        listed = await store.viz_list_timelines("other")

        assert [t.name for t in listed] == ["In other"]
        assert store.current_database == home

    async def test_unknown_graph_is_empty_not_an_error(self, store):
        assert list(await store.viz_list_timelines("no-such-graph")) == []


class TestVizListDecisions:
    """The snapshot reads a named graph's journal to leave declined boundary
    proposals undrawn, so the read names its graph and leaves the active
    connection where it found it."""

    async def test_returns_the_kinds_asked_for_newest_first(self, store):
        older = DecisionRecord(
            kind=DecisionKind.BOUNDARY_DECLINED,
            subject_ids=["n", "s"],
            covers=["q"],
            decided_at=datetime(2026, 9, 24, 12, 0, tzinfo=UTC),
        )
        newer = DecisionRecord(
            kind=DecisionKind.REOPENED,
            subject_ids=["n", "s"],
            covers=["q"],
            decided_at=datetime(2026, 9, 24, 12, 5, tzinfo=UTC),
        )
        other = DecisionRecord(kind=DecisionKind.INGEST, subject_ids=["n"])
        for record in (older, newer, other):
            await store.record_decision(record)

        listed = await store.viz_list_decisions(
            store.current_database,
            kinds=[DecisionKind.BOUNDARY_DECLINED, DecisionKind.REOPENED],
        )

        assert [record.id for record in listed] == [newer.id, older.id]
        assert listed[1].covers == ["q"]

    async def test_no_kinds_means_every_row(self, store):
        await store.record_decision(DecisionRecord(kind=DecisionKind.INGEST, subject_ids=["n"]))
        await store.record_decision(DecisionRecord(kind=DecisionKind.BOUNDARY, subject_ids=["n"]))

        assert len(await store.viz_list_decisions(store.current_database)) == 2

    async def test_reads_another_graph_without_switching_the_active_one(self, store):
        home = store.current_database
        await store.switch_database("other")
        await store.record_decision(DecisionRecord(kind=DecisionKind.INGEST, subject_ids=["x"]))
        await store.switch_database(home)

        listed = await store.viz_list_decisions("other")

        assert [record.subject_ids for record in listed] == [["x"]]
        assert store.current_database == home
        assert list(await store.viz_list_decisions(home)) == []

    async def test_unknown_graph_is_empty_not_an_error(self, store):
        assert list(await store.viz_list_decisions("no-such-graph")) == []


class TestVizListMetacontexts:
    """Metacontexts are named in the dashboard's metacontext filter, so the viz read
    must reach them the same way it reaches timelines — by graph, without
    moving the active connection."""

    async def test_returns_active_metacontexts(self, store):
        await store.store_metacontext(Metacontext(content="Real historical events"))

        listed = await store.viz_list_metacontexts(store.current_database)

        assert [mc.content for mc in listed] == ["Real historical events"]

    async def test_omits_superseded_metacontexts(self, store):
        await store.store_metacontext(
            Metacontext(content="Retired metacontext", status=NodeStatus.SUPERSEDED)
        )

        assert list(await store.viz_list_metacontexts(store.current_database)) == []

    async def test_reads_another_graph_without_switching_the_active_one(self, store):
        home = store.current_database
        await store.switch_database("other")
        await store.store_metacontext(Metacontext(content="Elsewhere"))
        await store.switch_database(home)

        listed = await store.viz_list_metacontexts("other")

        assert [mc.content for mc in listed] == ["Elsewhere"]
        assert store.current_database == home

    async def test_unknown_graph_is_empty_not_an_error(self, store):
        assert list(await store.viz_list_metacontexts("no-such-graph")) == []


class TestVizListEmbeddings:
    """A viewer that lays nodes out by meaning reads their vectors from a named
    graph, so the read names its graph and leaves the active connection where
    it found it, as the other viz reads do."""

    async def _embedded(self, store, *contents: str, model_id: str = "model-a"):
        facts = [Fact(content=content, source_id="s1") for content in contents]
        for i, fact in enumerate(facts):
            await store.store_node(fact)
            await store.store_embedding(
                EmbeddingRecord(item_id=fact.id, model_id=model_id, vector=[float(i), 0.5])
            )
        return facts

    async def test_no_items_named_means_every_embedding(self, store):
        facts = await self._embedded(store, "a", "b")

        listed = await store.viz_list_embeddings(store.current_database)

        assert {e.item_id for e in listed} == {f.id for f in facts}

    async def test_named_items_restrict_the_answer(self, store):
        kept, dropped = await self._embedded(store, "kept", "dropped")
        bare = Fact(content="unembedded", source_id="s1")
        await store.store_node(bare)

        listed = await store.viz_list_embeddings(
            store.current_database, item_ids=[kept.id, kept.id, bare.id, "no-such-item"]
        )

        assert [e.item_id for e in listed] == [kept.id]
        assert dropped.id not in {e.item_id for e in listed}

    async def test_the_model_filter_applies_with_and_without_items(self, store):
        [fact] = await self._embedded(store, "f", model_id="model-a")
        await store.store_embedding(
            EmbeddingRecord(item_id=fact.id, model_id="model-b", vector=[9.0, 9.0])
        )
        home = store.current_database

        everything = await store.viz_list_embeddings(home, model_id="model-b")
        by_item = await store.viz_list_embeddings(home, item_ids=[fact.id], model_id="model-b")

        assert [(e.model_id, e.vector) for e in everything] == [("model-b", [9.0, 9.0])]
        assert [(e.model_id, e.vector) for e in by_item] == [("model-b", [9.0, 9.0])]
        assert len(await store.viz_list_embeddings(home, item_ids=[fact.id])) == 2

    async def test_an_empty_list_matches_nothing(self, store):
        await self._embedded(store, "f")

        assert list(await store.viz_list_embeddings(store.current_database, item_ids=[])) == []

    async def test_vectors_come_back_whole(self, store):
        fact = Fact(content="v", source_id="s1")
        await store.store_node(fact)
        await store.store_embedding(
            EmbeddingRecord(item_id=fact.id, model_id="model-a", vector=[0.1, 0.2, 0.3])
        )

        [got] = await store.viz_list_embeddings(store.current_database, item_ids=[fact.id])

        assert got.vector == [0.1, 0.2, 0.3]
        assert got.model_id == "model-a"

    async def test_more_items_than_fit_in_one_statement(self, store):
        """Past the adapter's chunk size, where a batched fetch loses rows."""
        facts = await self._embedded(store, *(f"f{i}" for i in range(300)))

        listed = await store.viz_list_embeddings(
            store.current_database, item_ids=[f.id for f in facts]
        )

        assert sorted(e.item_id for e in listed) == sorted(f.id for f in facts)

    async def test_reads_another_graph_without_switching_the_active_one(self, store):
        home = store.current_database
        await self._embedded(store, "at home")
        await store.switch_database("other")
        [elsewhere] = await self._embedded(store, "elsewhere")
        await store.switch_database(home)

        listed = await store.viz_list_embeddings("other")
        named = await store.viz_list_embeddings("other", item_ids=[elsewhere.id])

        assert [e.item_id for e in listed] == [elsewhere.id]
        assert [e.item_id for e in named] == [elsewhere.id]
        assert store.current_database == home
        assert len(await store.viz_list_embeddings(home)) == 1

    async def test_unknown_graph_is_empty_not_an_error(self, store):
        assert list(await store.viz_list_embeddings("no-such-graph")) == []
        assert list(await store.viz_list_embeddings("no-such-graph", item_ids=["x"])) == []


class TestBackendName:
    """Every backend exposes a stable, human-readable `backend_name` label,
    surfaced to the visualization UI so a viewer can tell an in-memory store
    from a persistent one."""

    async def test_backend_name_is_a_known_label(self, store):
        assert store.backend_name in {"memory", "surrealdb", "sqlite", "postgres"}

    async def test_backend_name_matches_implementation(self, store):
        expected = _backend_classes()[type(store)]
        assert store.backend_name == expected

    async def test_location_says_where_the_graphs_live(self, store):
        """`location` is the answer to "where did my data go", given by the
        server rather than reconstructed from its configuration: prose, never
        empty, naming the process, the server or the directory."""
        location = store.location
        assert isinstance(location, str) and location.strip()
        if isinstance(store, SQLiteStorage):
            assert str(store._directory) in location
        elif isinstance(store, SurrealDBStorage):
            assert "mem://" in location
        elif store.backend_name == "postgres":
            _assert_names_the_server_and_hides_the_password(location)
        else:
            assert "process" in location


def _backend_classes() -> dict[type, str]:
    """Each backend class and the name it reports.

    Postgres only where its driver is installed: it is an optional extra, and
    where it is absent no Postgres store can exist to be checked.
    """
    classes = {InMemoryStorage: "memory", SurrealDBStorage: "surrealdb", SQLiteStorage: "sqlite"}
    with contextlib.suppress(ImportError):
        from epimemer.storage.postgres_adapter import PostgresStorage

        classes[PostgresStorage] = "postgres"
    return classes


def _assert_names_the_server_and_hides_the_password(location: str) -> None:
    """The host the DSN names is in the location; the password never is.

    The password is checked only where it is not also the host, the port or the
    database name, since `postgres` as both user's password and database is a
    common local setup and the location rightly names the database.
    """
    from psycopg.conninfo import conninfo_to_dict

    parts = conninfo_to_dict(os.environ[DSN_VARIABLE])
    if parts.get("host"):
        assert parts["host"] in location
    password = parts.get("password")
    shown = [str(parts.get(key, "")) for key in ("host", "port", "dbname")]
    if password and not any(password in part for part in shown):
        assert password not in location


class TestReflectCounter:
    """The "stores since last reflect" count is graph state, so it must behave
    identically on every backend: absent reads as zero, bumps accumulate, a
    reset reports what it cleared, and graphs never share a count."""

    async def test_unused_graph_reads_zero(self, store):
        assert await store.get_reflect_counter() == 0

    async def test_bump_returns_the_new_count(self, store):
        assert await store.bump_reflect_counter() == 1
        assert await store.bump_reflect_counter() == 2
        assert await store.get_reflect_counter() == 2

    async def test_completing_a_reflect_reports_the_previous_count(self, store):
        await store.bump_reflect_counter()
        await store.bump_reflect_counter()

        assert (await store.complete_reflect_round()).stores_cleared == 2
        assert await store.get_reflect_counter() == 0

    async def test_completing_on_an_untouched_graph_clears_nothing(self, store):
        assert (await store.complete_reflect_round()).stores_cleared == 0
        assert await store.get_reflect_counter() == 0

    async def test_counters_are_per_graph(self, store):
        original = store.current_database
        await store.bump_reflect_counter()
        await store.bump_reflect_counter()

        await store.switch_database("other_graph")
        assert await store.get_reflect_counter() == 0
        assert await store.bump_reflect_counter() == 1

        await store.switch_database(original)
        assert await store.get_reflect_counter() == 2


class TestReflectAttempt:
    async def test_only_the_latest_attempt_is_kept(self, store):
        assert await store.get_last_reflect_attempt() is None
        at = datetime(2026, 12, 21, tzinfo=UTC)
        for outcome, missing in (
            ("timed_out", ("pending_review", "archival_candidates")),
            ("partial", ("archival_candidates",)),
            ("completed", ()),
        ):
            attempt = ReflectAttempt(outcome=outcome, at=at, not_reached=missing)
            await store.set_last_reflect_attempt(attempt)
            assert await store.get_last_reflect_attempt() == attempt
            at += timedelta(microseconds=1)

    @pytest.mark.parametrize(
        ("timestamp", "rendered"),
        [
            ("2026-12-21T16:00:00", "2026-12-21T16:00:00.000000Z"),
            ("2026-12-21T17:00:00.000005+01:00", "2026-12-21T16:00:00.000005Z"),
        ],
    )
    async def test_timestamp_is_utc_to_the_microsecond(self, store, timestamp, rendered):
        attempt = ReflectAttempt(outcome="completed", at=datetime.fromisoformat(timestamp))
        assert attempt.model_dump(mode="json")["at"] == rendered
        await store.set_last_reflect_attempt(attempt)
        saved = await store.get_last_reflect_attempt()
        assert saved.at == datetime.fromisoformat(rendered)

    async def test_attempts_are_per_graph(self, store):
        original = store.current_database
        at = datetime(2026, 12, 21, tzinfo=UTC)
        failed = ReflectAttempt(outcome="timed_out", at=at)
        await store.set_last_reflect_attempt(failed)

        await store.switch_database("other_graph")
        assert await store.get_last_reflect_attempt() is None
        await store.set_last_reflect_attempt(ReflectAttempt(outcome="completed", at=at))

        await store.switch_database(original)
        assert await store.get_last_reflect_attempt() == failed

    async def test_recording_keeps_the_counter_and_round(self, store):
        await store.bump_reflect_counter()
        await store.set_reflect_round(3)
        assert await store.get_last_reflect_attempt() is None
        attempt = ReflectAttempt(outcome="completed", at=datetime(2026, 12, 21, tzinfo=UTC))
        await store.set_last_reflect_attempt(attempt)
        assert await store.get_reflect_counter() == 1
        assert await store.get_reflect_round() == 3

    @pytest.mark.parametrize("stores", [0, 2])
    async def test_completing_a_round_records_success(self, store, stores):
        previous = ReflectAttempt(
            outcome="partial", at=datetime(2026, 12, 21, tzinfo=UTC), not_reached=("similar_pairs",)
        )
        await store.set_last_reflect_attempt(previous)
        await store.set_reflect_counter(stores)
        before = datetime.now(UTC)
        await store.complete_reflect_round()
        after = datetime.now(UTC)
        saved = await store.get_last_reflect_attempt()
        assert saved.outcome == "completed"
        assert saved.not_reached == ()
        assert before <= saved.at <= after

    async def test_attempt_is_omitted_from_the_bundle(self, store):
        at = datetime(2026, 12, 21, tzinfo=UTC)

        async def exported():
            return bundle_bytes(
                await export_graph(
                    store, embedding_provider="mock", embedding_model_id="mock", exported_at=at
                )
            )

        before = await exported()
        await store.set_last_reflect_attempt(ReflectAttempt(outcome="timed_out", at=at))
        assert await exported() == before

    @pytest.mark.parametrize(
        "at",
        [
            datetime(9999, 12, 31, 23, 59, 59, tzinfo=timezone(timedelta(hours=-5))),
            datetime(1, 1, 1, 0, 0, 0, tzinfo=timezone(timedelta(hours=5))),
        ],
    )
    async def test_extreme_offset_timestamp_raises_validation_error(self, store, at):
        _ = store
        with pytest.raises(ValidationError):
            ReflectAttempt(outcome="completed", at=at)

    async def test_surrealdb_retries_write_conflict_on_attempt_and_bumps(self, store, monkeypatch):
        if not isinstance(store, SurrealDBStorage):
            return

        from epimemer.storage import surrealdb_adapter

        at = datetime(2026, 12, 21, 16, 0, 0, tzinfo=UTC)
        attempt = ReflectAttempt(outcome="partial", at=at, not_reached=("similar_pairs",))
        for target_query, action in (
            (surrealdb_adapter._ATTEMPT_SET, lambda: store.set_last_reflect_attempt(attempt)),
            (surrealdb_adapter._REFLECT_BUMP, store.bump_reflect_counter),
            (surrealdb_adapter._BACKUP_BUMP, store.bump_backup_counter),
        ):
            calls = 0
            original = store._query

            async def flaky(query, params=None, _target=target_query, _orig=original):
                nonlocal calls
                if query == _target:
                    calls += 1
                    if calls <= 2:
                        raise RuntimeError("Failed. This transaction can be retried")
                return await _orig(query, params)

            monkeypatch.setattr(store, "_query", flaky)
            await action()
            monkeypatch.undo()
            assert calls == 3

        assert await store.get_last_reflect_attempt() == attempt
        assert await store.get_reflect_counter() == 1
        assert await store.get_backup_counter() == 1


class TestAZeroVectorScoresZero:
    """Cosine similarity divides by both norms, and a zero vector has none.

    Every backend scores such a pair 0.0, the in-memory store's rule. SurrealDB's
    engine function answered NaN, and NaN sorts above every real score, so one
    zero vector stored anywhere took first place in every search.
    """

    async def _embedded(self, store, node_id: str, vector: list[float]) -> None:
        await store.store_node(Fact(id=node_id, content=node_id, source_id="s1"))
        await store.store_embedding(
            EmbeddingRecord(id=f"emb-{node_id}", item_id=node_id, model_id="m", vector=vector)
        )

    async def test_a_stored_zero_vector_ranks_by_a_score_of_zero(self, store):
        await self._embedded(store, "toward", [1.0, 0.0, 0.0])
        await self._embedded(store, "nothing", [0.0, 0.0, 0.0])
        await self._embedded(store, "away", [-1.0, 0.0, 0.0])

        hits = await store.vector_search([1.0, 0.0, 0.0], "m", k=3)

        assert [(item, round(score, 6)) for item, score in hits] == [
            ("toward", 1.0),
            ("nothing", 0.0),
            ("away", -1.0),
        ]

    async def test_a_zero_query_scores_every_node_zero(self, store):
        await self._embedded(store, "toward", [1.0, 0.0, 0.0])
        await self._embedded(store, "away", [-1.0, 0.0, 0.0])

        hits = await store.vector_search([0.0, 0.0, 0.0], "m", k=3)

        assert sorted(hits) == [("away", 0.0), ("toward", 0.0)]


class TestAReversalNamingAMissingSourceChangesNothing:
    """`reverse_merge_tx` puts the sources back, and a source that is not in
    the graph cannot be put back.

    Every backend refuses with a `KeyError` before anything changes. SurrealDB
    updated the missing row, which matched nothing, then deleted the survivor
    and reported success: the merged content was gone and nothing had returned.
    """

    async def test_it_is_refused_and_the_survivor_stays(self, store):
        sources = [Fact(id=f"src-{k}", content=f"source {k}", source_id="s1") for k in range(2)]
        for source in sources:
            await store.store_node(source)
        survivor = Fact(id="survivor", content="merged", source_id="s1")
        lineage = [
            NodeEdge(id=f"into-{k}", src_id=s.id, dst_id=survivor.id, type=EdgeType.MERGED_INTO)
            for k, s in enumerate(sources)
        ]
        await store.merge_nodes_tx(
            sources,
            survivor,
            EmbeddingRecord(id="emb-survivor", item_id=survivor.id, model_id="m", vector=[1.0]),
            lineage,
            merged_at=datetime(2026, 9, 1, tzinfo=UTC),
        )
        missing = Fact(id="never-stored", content="absent", source_id="s1")

        with pytest.raises(KeyError, match="never-stored"):
            await store.reverse_merge_tx(
                survivor,
                [*sources, missing],
                [],
                restored_at=datetime(2026, 9, 2, tzinfo=UTC),
                delete_edge_ids=[edge.id for edge in lineage],
            )

        assert (await store.get_node(survivor.id)).status is NodeStatus.ACTIVE
        assert [(await store.get_node(s.id)).status for s in sources] == [NodeStatus.MERGED] * 2
        assert sorted(e.id for e in await store.get_edges_to(survivor.id)) == ["into-0", "into-1"]
        assert [e.id for e in await store.get_embeddings_for_item(survivor.id)] == ["emb-survivor"]


class TestVectorSearchReturnsOnlyActiveNodes:
    """Retired nodes must never resurface through similarity search.

    This is the invariant the status filter exists for, and it is protocol-level:
    every backend promises it, and each implements it its own way, the in-memory
    store by filtering candidates before ranking and SurrealDB inside (or
    alongside) the ranking query. Single-backend tests alone would let an
    optimisation to one implementation quietly weaken it.

    The last test here is the one with teeth: a backend that filters *after*
    taking the top k satisfies every other assertion while silently returning
    fewer results than asked for.
    """

    async def _stored(self, store, node, vector, *, model_id="test"):
        await store.store_node(node)
        await store.store_embedding(
            EmbeddingRecord(item_id=node.id, model_id=model_id, vector=vector)
        )
        return node

    async def test_superseded_nodes_never_resurface(self, store):
        topic = await self._stored(store, Topic(content="ML", source_id="s1"), [1.0, 0.0, 0.0])
        await store.set_node_status_tx([topic], status=NodeStatus.SUPERSEDED, at=datetime.now(UTC))

        # An exact match on the query vector: only the status filter can hide it.
        results = await store.vector_search([1.0, 0.0, 0.0], "test", k=5)

        assert all(item_id != topic.id for item_id, _ in results)

    async def test_merged_nodes_never_resurface(self, store):
        topic = await self._stored(store, Topic(content="ML", source_id="s1"), [1.0, 0.0, 0.0])
        await store.set_node_status_tx([topic], status=NodeStatus.MERGED, at=datetime.now(UTC))

        results = await store.vector_search([1.0, 0.0, 0.0], "test", k=5)

        assert all(item_id != topic.id for item_id, _ in results)

    async def test_active_nodes_are_still_returned(self, store):
        """The filter must not be so eager that it hides live nodes."""
        topic = await self._stored(store, Topic(content="ML", source_id="s1"), [1.0, 0.0, 0.0])

        results = await store.vector_search([0.9, 0.1, 0.0], "test", k=5)

        assert [item_id for item_id, _ in results] == [topic.id]

    async def test_the_type_filter_also_excludes_inactive(self, store):
        """The typed path is a separate query on every backend."""
        topic = await self._stored(store, Topic(content="ML", source_id="s1"), [1.0, 0.0, 0.0])
        live = await self._stored(store, Topic(content="AI", source_id="s1"), [0.9, 0.1, 0.0])
        await store.set_node_status_tx([topic], status=NodeStatus.SUPERSEDED, at=datetime.now(UTC))

        results = await store.vector_search([1.0, 0.0, 0.0], "test", k=5, node_type=NodeType.TOPIC)

        assert [item_id for item_id, _ in results] == [live.id]

    async def test_inactive_nodes_do_not_consume_the_k_budget(self, store):
        """`k` counts results the caller can use, not rows the backend looked at.

        Six retired nodes score *above* every live one here, so an implementation
        that ranks first and filters second returns nothing while three perfectly
        good matches sit just below the cut. Retrieval would silently go blind on
        any graph with a lot of history — which is exactly the graph that has
        been in use longest.
        """
        retired = [
            await self._stored(
                store,
                Fact(content=f"retired {i}", source_id="s1"),
                [1.0, 0.01 * i, 0.0],
            )
            for i in range(6)
        ]
        await store.set_node_status_tx(retired, status=NodeStatus.SUPERSEDED, at=datetime.now(UTC))
        live = [
            await self._stored(
                store,
                Fact(content=f"live {i}", source_id="s1"),
                [0.6, 0.8 - 0.01 * i, 0.0],
            )
            for i in range(3)
        ]

        results = await store.vector_search([1.0, 0.0, 0.0], "test", k=3)

        assert sorted(item_id for item_id, _ in results) == sorted(n.id for n in live)


class TestBatchedEdgeFetch:
    """get_edges_for answers many nodes in one call.

    The oracle throughout is the pair it batches: whatever
    `get_edges_from`/`get_edges_to` say about a node one at a time,
    `get_edges_for` must say about that node in bulk. Only the number of
    round-trips is meant to change.

    Two things a batched implementation can get wrong that a per-node one
    cannot: losing the *association* between a node and its edges (SurrealDB
    returns one flat result set that has to be re-grouped in Python), and
    dropping nodes that have no edges (a `GROUP BY`-shaped answer has no row for
    them, so the caller cannot tell "no edges" from "never asked").
    """

    async def _triangle(self, store):
        """a → b, b → c, and a self-loop on c, with distinguishable types."""
        a = Fact(content="a", source_id="s1")
        b = Fact(content="b", source_id="s1")
        c = Fact(content="c", source_id="s1")
        for node in (a, b, c):
            await store.store_node(node)
        edges = [
            NodeEdge(src_id=a.id, dst_id=b.id, type=EdgeType.SUPPORTS),
            NodeEdge(src_id=b.id, dst_id=c.id, type=EdgeType.SUPPORTS),
            NodeEdge(src_id=a.id, dst_id=c.id, type=EdgeType.CONTRADICTION),
            NodeEdge(src_id=c.id, dst_id=c.id, type=EdgeType.RELATED, label="self"),
        ]
        for edge in edges:
            await store.store_edge(edge)
        return a, b, c

    async def _agrees_with_singles(self, store, ids, *, edge_type=None):
        """Assert both directions match the per-node methods for every id."""
        for direction, single in (
            ("from", store.get_edges_from),
            ("to", store.get_edges_to),
        ):
            batched = await store.get_edges_for(ids, direction=direction, edge_type=edge_type)
            for node_id in ids:
                expected = await single(node_id, edge_type=edge_type)
                assert {e.id for e in batched[node_id]} == {e.id for e in expected}, (
                    f"direction={direction} disagreed for {node_id}"
                )

    async def test_it_agrees_with_the_per_node_methods(self, store):
        a, b, c = await self._triangle(store)
        await self._agrees_with_singles(store, [a.id, b.id, c.id])

    async def test_the_type_filter_agrees_too(self, store):
        a, b, c = await self._triangle(store)
        await self._agrees_with_singles(store, [a.id, b.id, c.id], edge_type=EdgeType.SUPPORTS)

    async def test_every_requested_id_gets_a_key(self, store):
        """Including ids with no matching edges, and ids that are not nodes.

        Absence must mean "you did not ask", never "there were none" — callers
        iterate the map and a missing key would silently skip a node.
        """
        a, b, c = await self._triangle(store)
        result = await store.get_edges_for([a.id, c.id, "no-such-node"], direction="to")

        assert set(result) == {a.id, c.id, "no-such-node"}
        assert result[a.id] == []  # nothing points at `a`
        assert result["no-such-node"] == []
        assert len(result[c.id]) == 3  # b→c, a→c, and c's self-loop

    async def test_a_self_loop_appears_at_both_of_its_endpoints(self, store):
        _, _, c = await self._triangle(store)

        outgoing = await store.get_edges_for([c.id], direction="from")
        incoming = await store.get_edges_for([c.id], direction="to")

        loop = {e.id for e in outgoing[c.id]} & {e.id for e in incoming[c.id]}
        assert len(loop) == 1

    async def test_repeated_ids_collapse_to_one_entry(self, store):
        a, b, _ = await self._triangle(store)
        result = await store.get_edges_for([a.id, a.id, b.id], direction="from")

        assert set(result) == {a.id, b.id}
        assert len(result[a.id]) == 2

    async def test_no_ids_is_no_work_and_an_empty_map(self, store):
        await self._triangle(store)
        assert await store.get_edges_for([], direction="from") == {}
        assert await store.get_edges_for([], direction="to") == {}

    async def test_edges_come_back_whole(self, store):
        """The batched path must not return a projection.

        Callers read `label`, `kind`, `weight` and `metadata` off these edges —
        `list_relations` groups by label+kind — so a `SELECT src_id, dst_id`
        would satisfy every other test here and still break them.
        """
        src = Fact(content="src", source_id="s1")
        dst = Fact(content="dst", source_id="s1")
        await store.store_node(src)
        await store.store_node(dst)
        edge = NodeEdge(
            src_id=src.id,
            dst_id=dst.id,
            type=EdgeType.RELATED,
            label="published_by",
            kind="attribution",
            weight=0.25,
            metadata={"note": "kept"},
        )
        await store.store_edge(edge)

        got = (await store.get_edges_for([src.id], direction="from"))[src.id][0]

        assert got.id == edge.id
        assert got.label == "published_by"
        assert got.kind == "attribution"
        assert got.weight == 0.25
        assert got.metadata == {"note": "kept"}

    async def _topic_and_spokes(self, store, count: int):
        topic = Topic(content="topic", source_id="s1")
        await store.store_node(topic)
        facts = [Fact(content=f"f{i}", source_id="s1") for i in range(count)]
        for fact in facts:
            await store.store_node(fact)
            await store.store_edge(
                NodeEdge(src_id=fact.id, dst_id=topic.id, type=EdgeType.SUPPORTS)
            )
        return topic, facts

    @pytest.mark.parametrize("count", [40, 250])
    async def test_a_large_request_answers_the_same_as_a_small_one(self, store, count):
        """Both sides of the adapter's `IN`-versus-scan seam.

        SurrealDB evaluates `IN` per row instead of through the index, so past
        a measured size the adapter stops asking for the ids and reads the
        candidate rows instead. That is a second code path, and a second code
        path is where a batched fetch quietly starts dropping rows — so the
        cheap branch and the expensive one are asserted to agree. 40 is below
        the crossover and 250 above it, both small enough for the default suite.
        """
        topic, facts = await self._topic_and_spokes(store, count)

        result = await store.get_edges_for(
            [f.id for f in facts], direction="from", edge_type=EdgeType.SUPPORTS
        )

        assert len(result) == count
        assert all(len(result[f.id]) == 1 for f in facts)
        assert {result[f.id][0].dst_id for f in facts} == {topic.id}

    async def test_the_large_path_returns_only_what_was_asked_for(self, store):
        """The scan branch reads rows nobody asked about; none may leak out.

        It fetches by type rather than by id, so every edge of that type comes
        back and the ids are matched here. A node outside the request must not
        appear in the map, and its edges must not be attributed to one inside.
        """
        topic, facts = await self._topic_and_spokes(store, 150)
        stranger = Fact(content="stranger", source_id="s2")
        await store.store_node(stranger)
        await store.store_edge(
            NodeEdge(src_id=stranger.id, dst_id=topic.id, type=EdgeType.SUPPORTS)
        )

        asked = [f.id for f in facts]
        result = await store.get_edges_for(asked, direction="from", edge_type=EdgeType.SUPPORTS)

        assert set(result) == set(asked)
        assert stranger.id not in result
        assert all(len(result[node_id]) == 1 for node_id in asked)

    async def test_the_large_path_still_honours_no_type_filter(self, store):
        """Without a type the scan reads the whole edge table — same contract."""
        topic, facts = await self._topic_and_spokes(store, 150)
        extra = NodeEdge(src_id=facts[0].id, dst_id=topic.id, type=EdgeType.RELATED, label="also")
        await store.store_edge(extra)

        result = await store.get_edges_for([f.id for f in facts], direction="from")

        assert len(result[facts[0].id]) == 2
        assert all(len(result[f.id]) == 1 for f in facts[1:])


class TestBatchedNodeFetch:
    """get_nodes answers many ids in a bounded number of statements.

    The oracle is `get_node`, one id at a time. On SurrealDB the single-node
    form cannot know which table holds an id, so it probes topic, then fact,
    then inference and pays for each miss — 2,104 round-trips for 900 nodes in
    one `reflect`. Only that cost is meant to change.

    Unlike `get_edges_for`, an id that is not a node is *absent* from the map
    rather than present with an empty value: a list has an empty value and a
    node does not, so `result.get(id)` matches `await get_node(id)`.
    """

    async def _mixed(self, store):
        """One node of each type, since the adapter reads them from three tables."""
        nodes = [
            Topic(content="a topic", source_id="s1"),
            Fact(content="a fact", source_id="s1"),
            Inference(content="an inference", source_id="s1"),
        ]
        for node in nodes:
            await store.store_node(node)
        return nodes

    async def test_it_agrees_with_the_single_node_method(self, store):
        nodes = await self._mixed(store)

        batched = await store.get_nodes([n.id for n in nodes])

        for node in nodes:
            expected = await store.get_node(node.id)
            assert batched[node.id].id == expected.id
            assert batched[node.id].content == expected.content
            assert type(batched[node.id]) is type(expected)

    async def test_an_id_that_is_not_a_node_is_absent(self, store):
        nodes = await self._mixed(store)

        result = await store.get_nodes([nodes[0].id, "no-such-node"])

        assert set(result) == {nodes[0].id}
        assert result.get("no-such-node") is None

    async def test_repeated_ids_collapse_to_one_entry(self, store):
        nodes = await self._mixed(store)
        result = await store.get_nodes([nodes[0].id, nodes[0].id, nodes[1].id])
        assert set(result) == {nodes[0].id, nodes[1].id}

    async def test_no_ids_is_no_work_and_an_empty_map(self, store):
        await self._mixed(store)
        assert await store.get_nodes([]) == {}

    async def test_retired_nodes_come_back_too(self, store):
        """`get_node` ignores status, so this must as well.

        Callers reach for a node by id when they already hold a reference to
        it — a lineage edge, an archived candidate — and filtering by status
        here would turn a batched read into a silently different question.
        """
        nodes = await self._mixed(store)
        await store.set_node_status_tx([nodes[1]], status=NodeStatus.ARCHIVED, at=datetime.now(UTC))

        result = await store.get_nodes([n.id for n in nodes])

        assert set(result) == {n.id for n in nodes}
        assert result[nodes[1].id].status is NodeStatus.ARCHIVED

    async def test_nodes_come_back_whole(self, store):
        """Callers read content, value signals and metadata off these."""
        fact = Fact(
            content="whole",
            source_id="s1",
            value=ValueSignal(importance=0.9),
            metadata={"note": "kept"},
        )
        await store.store_node(fact)

        got = (await store.get_nodes([fact.id]))[fact.id]

        assert got.content == "whole"
        assert got.value.importance == 0.9
        assert got.metadata == {"note": "kept"}

    async def test_more_ids_than_fit_in_one_statement(self, store):
        """Past the adapter's chunk size, where a batched fetch loses rows."""
        facts = [Fact(content=f"f{i}", source_id="s1") for i in range(300)]
        for fact in facts:
            await store.store_node(fact)

        result = await store.get_nodes([f.id for f in facts])

        assert len(result) == 300
        assert {result[f.id].content for f in facts} == {f"f{i}" for i in range(300)}


class TestBatchedEmbeddingFetch:
    """get_embeddings_for_items answers many items in one round-trip.

    The oracle is `get_embeddings_for_item`. Vectors are the heaviest rows in
    the store and every phase of `reflect` that compares them was reading them
    one item at a time.
    """

    async def _embedded(self, store, count: int, model_id: str = "model-a"):
        facts = [Fact(content=f"f{i}", source_id="s1") for i in range(count)]
        for i, fact in enumerate(facts):
            await store.store_node(fact)
            await store.store_embedding(
                EmbeddingRecord(item_id=fact.id, model_id=model_id, vector=[float(i), 0.5])
            )
        return facts

    async def test_it_agrees_with_the_single_item_method(self, store):
        facts = await self._embedded(store, 3)

        batched = await store.get_embeddings_for_items([f.id for f in facts])

        for fact in facts:
            expected = await store.get_embeddings_for_item(fact.id)
            assert [e.vector for e in batched[fact.id]] == [e.vector for e in expected]

    async def test_the_model_filter_agrees_too(self, store):
        fact = (await self._embedded(store, 1, model_id="model-a"))[0]
        await store.store_embedding(
            EmbeddingRecord(item_id=fact.id, model_id="model-b", vector=[9.0, 9.0])
        )

        batched = await store.get_embeddings_for_items([fact.id], model_id="model-a")

        assert len(batched[fact.id]) == 1
        assert batched[fact.id][0].model_id == "model-a"
        assert len(await store.get_embeddings_for_item(fact.id)) == 2

    async def test_every_requested_id_gets_a_key(self, store):
        """Including items with no embedding, and ids that are not items."""
        facts = await self._embedded(store, 1)
        bare = Fact(content="unembedded", source_id="s1")
        await store.store_node(bare)

        result = await store.get_embeddings_for_items([facts[0].id, bare.id, "no-such-item"])

        assert set(result) == {facts[0].id, bare.id, "no-such-item"}
        assert result[bare.id] == []
        assert result["no-such-item"] == []
        assert len(result[facts[0].id]) == 1

    async def test_repeated_ids_collapse_to_one_entry(self, store):
        facts = await self._embedded(store, 2)
        result = await store.get_embeddings_for_items([facts[0].id, facts[0].id, facts[1].id])
        assert set(result) == {facts[0].id, facts[1].id}
        assert len(result[facts[0].id]) == 1

    async def test_no_ids_is_no_work_and_an_empty_map(self, store):
        await self._embedded(store, 1)
        assert await store.get_embeddings_for_items([]) == {}

    async def test_vectors_come_back_whole(self, store):
        """A projection would satisfy every other test here and break ranking."""
        fact = Fact(content="v", source_id="s1")
        await store.store_node(fact)
        await store.store_embedding(
            EmbeddingRecord(item_id=fact.id, model_id="model-a", vector=[0.1, 0.2, 0.3])
        )

        got = (await store.get_embeddings_for_items([fact.id]))[fact.id][0]

        assert got.vector == [0.1, 0.2, 0.3]
        assert got.model_id == "model-a"
        assert got.item_id == fact.id

    async def test_more_ids_than_fit_in_one_statement(self, store):
        """Past the adapter's chunk size, where a batched fetch loses rows."""
        facts = await self._embedded(store, 300)

        result = await store.get_embeddings_for_items([f.id for f in facts])

        assert len(result) == 300
        assert all(len(result[f.id]) == 1 for f in facts)
        assert {result[f.id][0].vector[0] for f in facts} == {float(i) for i in range(300)}


class TestArchivalStatus:
    """`ARCHIVED` is how an *active* node leaves the active set.

    Everything else that retires a node (supersede, merge) says the node was
    wrong or duplicated. Archival says it was trivial — the hygiene arm of the
    review loop — and it is the first status flip applied to nodes that are
    otherwise perfectly good, so the exclusion has to hold on every backend
    rather than only where it was implemented.
    """

    async def _stored(self, store, node, vector):
        await store.store_node(node)
        await store.store_embedding(
            EmbeddingRecord(item_id=node.id, model_id="test", vector=vector)
        )
        return node

    async def test_archived_nodes_excluded_from_queries(self, store):
        keep = await self._stored(store, Fact(content="kept", source_id="s1"), [1.0, 0.0, 0.0])
        junk = await self._stored(store, Fact(content="trivial", source_id="s1"), [1.0, 0.0, 0.0])
        at = datetime.now(UTC)

        await store.set_node_status_tx([junk], status=NodeStatus.ARCHIVED, at=at)

        active_ids = {n.id for n in await store.query_nodes(status=NodeStatus.ACTIVE)}
        assert keep.id in active_ids
        assert junk.id not in active_ids

        # An exact match on the query vector: only the status filter can hide it.
        found = {item_id for item_id, _ in await store.vector_search([1.0, 0.0, 0.0], "test", k=5)}
        assert keep.id in found
        assert junk.id not in found

        archived = await store.query_nodes(status=NodeStatus.ARCHIVED)
        assert [n.id for n in archived] == [junk.id]
        assert archived[0].superseded_at is not None

    async def test_restore_returns_an_archived_node_to_active(self, store):
        junk = await self._stored(store, Fact(content="trivial", source_id="s1"), [1.0, 0.0, 0.0])
        await store.set_node_status_tx([junk], status=NodeStatus.ARCHIVED, at=datetime.now(UTC))

        await store.set_node_status_tx([junk], status=NodeStatus.ACTIVE, at=datetime.now(UTC))

        active_ids = {n.id for n in await store.query_nodes(status=NodeStatus.ACTIVE)}
        assert junk.id in active_ids

    async def test_lifecycle_episodes_round_trip(self, store):
        """The episode list is storage state, so every backend must keep it.

        Written as parity rather than as an in-memory test because it is a
        protocol field: a backend that accepts the write and loses the list on
        read makes the durable history silently backend-dependent.
        """
        old = await self._stored(
            store, Fact(content="the earlier claim", source_id="s1"), [1.0, 0.0, 0.0]
        )
        new = Fact(content="what replaced it", source_id="s1")
        at = datetime(2026, 6, 15, tzinfo=UTC)
        await store.supersede_node_tx(
            old,
            new,
            EmbeddingRecord(item_id=new.id, model_id="test", vector=[1.0, 0.0, 0.0]),
            NodeEdge(src_id=old.id, dst_id=new.id, type=EdgeType.TEMPORALLY_FOLLOWED_BY),
            status=NodeStatus.HISTORICAL,
            superseded_at=at,
        )

        retired = await store.get_node(old.id)
        assert len(retired.lifecycle) == 1
        episode = retired.lifecycle[0]
        assert episode.retired_at == at
        assert episode.because is NodeStatus.HISTORICAL
        assert episode.counterpart == new.id
        assert episode.restored_at is None

        came_back = datetime(2026, 6, 20, tzinfo=UTC)
        await store.set_node_status_tx(
            [retired],
            status=NodeStatus.ACTIVE,
            at=came_back,
        )

        back = await store.get_node(old.id)
        assert back.status is NodeStatus.ACTIVE
        assert back.superseded_at is None
        # Append-only: the retirement is still there, now with its end.
        assert len(back.lifecycle) == 1
        assert back.lifecycle[0].retired_at == at
        assert back.lifecycle[0].restored_at == came_back

    async def test_archival_appends_an_episode_without_a_counterpart(self, store):
        """Archival retires a node too, and nothing superseded it. The episode
        records the retirement; `counterpart` is honestly empty rather than
        borrowed from somewhere."""
        junk = await self._stored(store, Fact(content="trivial", source_id="s1"), [1.0, 0.0, 0.0])
        at = datetime(2026, 6, 15, tzinfo=UTC)
        await store.set_node_status_tx(
            [junk],
            status=NodeStatus.ARCHIVED,
            at=at,
        )

        archived = await store.get_node(junk.id)
        assert [(e.retired_at, e.because, e.counterpart) for e in archived.lifecycle] == [
            (at, NodeStatus.ARCHIVED, None)
        ]

    async def test_archival_flip_is_atomic(self, store):
        """A failure part-way through leaves *every* node active.

        Half an approved archival batch is worse than none of it: the agent is
        told what was archived, and a partial flip makes that report a lie.
        """
        nodes = [
            await self._stored(store, Fact(content=f"junk {i}", source_id="s1"), [1.0, 0.0, 0.0])
            for i in range(3)
        ]
        missing = Fact(content="never stored", source_id="s1")

        # A `KeyError` naming the node, on every backend, so a caller catches
        # one thing whichever is configured. SurrealDB used to raise a
        # `RuntimeError` carrying the text of the statement that refused.
        with pytest.raises(KeyError, match=missing.id):
            await store.set_node_status_tx(
                [*nodes, missing],
                status=NodeStatus.ARCHIVED,
                at=datetime.now(UTC),
            )

        active_ids = {n.id for n in await store.query_nodes(status=NodeStatus.ACTIVE)}
        assert {n.id for n in nodes} <= active_ids


class TestLifecycleComesFromTheStoredRow:
    """A retirement appends to the history **in the database**, not the caller's.

    Every transaction here takes node objects, and each one has to decide
    whether the argument is a *request* — which nodes to retire — or a
    *snapshot* of their state. It is a request: a caller holding a node it
    loaded before an earlier retirement carries a stale `lifecycle`, and
    appending to that silently drops every episode since.

    Parity rather than a SurrealDB test because SurrealDB and the in-memory store
    once answered differently: `InMemoryStorage` always re-read the stored node, so the same
    call produced two different histories depending on where it ran. The failure
    is invisible from behaviour — the node ends up with the right status either
    way, and only the record of how it got there is short.
    """

    RETIRED = datetime(2026, 1, 1, tzinfo=UTC)
    CAME_BACK = datetime(2026, 2, 1, tzinfo=UTC)
    AGAIN = datetime(2026, 3, 1, tzinfo=UTC)

    async def _out_and_back(self, store, content: str):
        """A node that has left the active set once and returned.

        Returns it with a copy of itself as it was *before* any of that — the
        object a caller that loaded early would still be holding.
        """
        node = Fact(content=content, source_id="s1")
        await store.store_node(node)
        stale = node.model_copy(deep=True)
        await store.set_node_status_tx([node], status=NodeStatus.ARCHIVED, at=self.RETIRED)
        await store.set_node_status_tx([node], status=NodeStatus.ACTIVE, at=self.CAME_BACK)
        return node, stale

    async def test_supersede_appends_to_the_stored_history(self, store):
        old, stale = await self._out_and_back(store, "the earlier claim")
        new = Fact(content="the corrected claim", source_id="s2")

        await store.supersede_node_tx(
            stale,
            new,
            EmbeddingRecord(item_id=new.id, model_id="test", vector=[0.0, 1.0, 0.0]),
            NodeEdge(src_id=old.id, dst_id=new.id, type=EdgeType.SUPERSEDED_BY),
            status=NodeStatus.CORRECTED,
            superseded_at=self.AGAIN,
        )

        stored = await store.get_node(old.id)
        assert [(e.retired_at, e.restored_at) for e in stored.lifecycle] == [
            (self.RETIRED, self.CAME_BACK),
            (self.AGAIN, None),
        ]
        assert stored.lifecycle[-1].counterpart == new.id

    async def test_supersede_by_existing_appends_to_the_stored_history(self, store):
        old, stale = await self._out_and_back(store, "the earlier claim")
        keeper = Fact(content="the claim already there", source_id="s2")
        await store.store_node(keeper)

        await store.supersede_by_existing_tx(
            stale,
            keeper.id,
            NodeEdge(src_id=old.id, dst_id=keeper.id, type=EdgeType.SUPERSEDED_BY),
            status=NodeStatus.CORRECTED,
            superseded_at=self.AGAIN,
        )

        stored = await store.get_node(old.id)
        assert [(e.retired_at, e.restored_at) for e in stored.lifecycle] == [
            (self.RETIRED, self.CAME_BACK),
            (self.AGAIN, None),
        ]
        assert stored.lifecycle[-1].counterpart == keeper.id

    async def test_archiving_appends_to_the_stored_history(self, store):
        node, stale = await self._out_and_back(store, "trivial")

        await store.set_node_status_tx([stale], status=NodeStatus.ARCHIVED, at=self.AGAIN)

        stored = await store.get_node(node.id)
        assert [(e.retired_at, e.restored_at) for e in stored.lifecycle] == [
            (self.RETIRED, self.CAME_BACK),
            (self.AGAIN, None),
        ]

    async def test_restoring_closes_the_stored_open_episode(self, store):
        """The return branch fails the other way: it writes *less*, not more.

        `with_return` is a no-op on a history with nothing open, so a caller's
        pre-archival copy would have written an empty list straight over the
        episode that was there — losing the retirement as well as its return.
        """
        node = Fact(content="trivial", source_id="s1")
        await store.store_node(node)
        stale = node.model_copy(deep=True)
        await store.set_node_status_tx([node], status=NodeStatus.ARCHIVED, at=self.RETIRED)

        await store.set_node_status_tx([stale], status=NodeStatus.ACTIVE, at=self.CAME_BACK)

        stored = await store.get_node(node.id)
        assert [(e.retired_at, e.restored_at) for e in stored.lifecycle] == [
            (self.RETIRED, self.CAME_BACK)
        ]


class TestLexicalSearch:
    """`text_search` is the first protocol method where the backends genuinely
    differ: SurrealDB scores in-engine with its own analyzer, the in-memory
    backend scores in Python (`storage/bm25.py`). Exact score parity is not
    achievable — the stemmers alone disagree — so what is asserted here is what
    is achievable and what callers actually depend on: the same *set* of hits
    for an unambiguous term, the same order where scores are unambiguous, and
    the same answers to the three rules that decide membership.

    Corpora here are five documents wide on purpose. IDF is `log((N - n + 0.5) /
    (n + 0.5))`, so nothing can score above zero until a term is in fewer than
    half the corpus: a two-document fixture makes every result empty and reads
    as a broken implementation.
    """

    TICKETS = (
        "Ticket JIRA-4417 was closed after the deployment rollback",
        "Ticket JIRA-4418 remains open pending the deployment review",
        "The deployment pipeline was rewritten last quarter",
        "Nothing here concerns tickets at all",
        "A note about the weather this morning",
    )

    async def _facts(self, store, contents=None) -> list[Fact]:
        facts = [
            Fact(content=content, source_id="s1")
            for content in (contents if contents is not None else self.TICKETS)
        ]
        for fact in facts:
            await store.store_node(fact)
        return facts

    async def test_text_search_agrees_across_backends_on_a_rare_term(self, store):
        """Set parity, §4: the rare identifier finds its node and only its node.

        The near-miss shares every token of `JIRA-4417` except `4417`, so a
        backend whose match is disjunctive rather than conjunctive returns both
        and fails here.
        """
        facts = await self._facts(store)

        hits = await store.text_search(["JIRA-4417"], corpus="nodes", node_type=NodeType.FACT)

        assert [node_id for node_id, _ in hits] == [facts[0].id]

    async def test_text_search_is_or_across_terms(self, store):
        """§2.4's trap, asserted against `text_search` directly.

        Never route this through `search`: the vector arm supplies results even
        when a conjunctive lexical arm returns nothing, so the fused version of
        this test passes without testing anything.

        Both halves matter. A single `@@` over both terms returns `[]` — the
        multi-word prose query that silently degrades to vector-only. And the
        scores must be *unchanged* by the absent term, or "contributes nothing"
        would mean "contributes something negative".
        """
        await self._facts(store)

        both = await store.text_search(
            ["rollback", "zzzznotpresent"], corpus="nodes", node_type=NodeType.FACT
        )
        alone = await store.text_search(["rollback"], corpus="nodes", node_type=NodeType.FACT)

        assert [node_id for node_id, _ in both] == [node_id for node_id, _ in alone]
        assert both
        for (_, with_absent), (_, without) in zip(both, alone, strict=True):
            assert with_absent == pytest.approx(without, rel=1e-9)

    async def test_zero_scored_matches_never_reach_fusion(self, store):
        """R1: the IDF floor zeroes the score, and the hit list drops the row.

        `deployment` is in three of five facts. It still *matches* them — the
        clamp is on the score, not on membership — and a zero-scored row
        surviving into rank fusion would arrive at an arbitrary tie rank and
        fuse almost as strongly as the best real hit.
        """
        await self._facts(store)

        assert (
            await store.text_search(["deployment"], corpus="nodes", node_type=NodeType.FACT) == []
        )

    async def test_a_rare_term_outranks_a_less_rare_one(self, store):
        """Order parity where the scores are unambiguous, §4. Within one list
        only — there is no order across node types to assert.

        The tokens are invented rather than English because one backend stems
        and the other does not: an ordinary word here would be asserting that
        Snowball and this test agree about its root, which is the one thing §4
        says not to depend on.
        """
        await self._facts(
            store,
            [
                "zqxx wobble",
                "wobble frunk",
                "grelt frunk",
                "plink grelt",
                "snorf plink",
            ],
        )

        hits = await store.text_search(["zqxx", "wobble"], corpus="nodes", node_type=NodeType.FACT)

        # `zqxx` is in one of five and `wobble` in two, so the fact holding both
        # outranks the fact holding only the commoner one.
        assert len(hits) == 2
        assert hits[0][1] > hits[1][1]

    async def test_same_term_clamps_in_one_table_and_scores_in_another(self, store):
        """R5/R6: BM25's corpus is one node table, not the graph.

        `orbit` is in three of five facts and one of five topics. It says
        nothing about which fact you want and quite a lot about which topic —
        which is the honest reading, not an artefact. A backend that scored one
        merged corpus gets a single answer for both and fails here.
        """
        await self._facts(
            store,
            [
                "orbit correction burn scheduled",
                "orbit decay measured again",
                "orbit insertion completed",
                "unrelated ground station note",
                "another unrelated note entirely",
            ],
        )
        for content in (
            "orbit",
            "ground stations",
            "telemetry",
            "propulsion",
            "mission planning",
        ):
            await store.store_node(Topic(content=content, source_id="s1"))

        facts = await store.text_search(["orbit"], corpus="nodes", node_type=NodeType.FACT)
        topics = await store.text_search(["orbit"], corpus="nodes", node_type=NodeType.TOPIC)

        assert facts == []
        assert len(topics) == 1 and topics[0][1] > 0

    async def test_text_search_requires_a_node_type_for_the_node_corpus(self, store):
        """R5, as a contract rather than a convention: there is no cross-table
        score with which to merge two node types into one ranked list."""
        with pytest.raises(ValueError):
            await store.text_search(["anything"], corpus="nodes")

    async def test_a_corrected_node_is_not_a_lexical_seed(self, store):
        """R7: the index matches every row whatever its status; the gate does not.

        A CORRECTED node is a claim concluded *wrong*. Without a status gate it
        comes back as a lexical seed, ranked highest exactly when it holds the
        rare identifier the caller searched for.
        """
        facts = await self._facts(store)
        await store.set_node_status_tx(
            [facts[0]], status=NodeStatus.CORRECTED, at=datetime.now(UTC)
        )

        assert await store.text_search(["JIRA-4417"], corpus="nodes", node_type=NodeType.FACT) == []
        # ...and it is reachable when explicitly asked for, exactly as
        # `query_nodes` treats status.
        corrected = await store.text_search(
            ["JIRA-4417"],
            corpus="nodes",
            node_type=NodeType.FACT,
            statuses=frozenset({NodeStatus.CORRECTED}),
        )
        assert [node_id for node_id, _ in corrected] == [facts[0].id]

    async def test_both_seed_routes_take_the_same_status_set(self, store):
        """History-by-default retrieval: a hybrid search asks one set of both
        arms, so both take a set.

        The asymmetry this closes was real and one-sided — `vector_search` went
        plural for recurrence while this stayed singular — and it would have
        surfaced as a node reachable only by a rare identifier going missing
        exactly when the caller asked to see history.
        """
        facts = await self._facts(store)
        await store.set_node_status_tx(
            [facts[0]], status=NodeStatus.HISTORICAL, at=datetime.now(UTC)
        )

        both = await store.text_search(
            ["JIRA-4417", "rollback"],
            corpus="nodes",
            node_type=NodeType.FACT,
            statuses=frozenset({NodeStatus.ACTIVE, NodeStatus.HISTORICAL}),
        )
        assert facts[0].id in {node_id for node_id, _ in both}

    async def test_retiring_a_node_does_not_change_what_the_rest_score(self, store):
        """The statistics note in R7, pinned so nobody chases it as a bug.

        `WHERE` exclusion does not change the index's corpus counts, so IDF is
        computed over every row in the table however many are retired. A backend
        that scored only what it was about to return would compute different
        numbers from the same graph.
        """
        facts = await self._facts(store)
        before = await store.text_search(["rollback"], corpus="nodes", node_type=NodeType.FACT)

        await store.set_node_status_tx(
            [facts[2]], status=NodeStatus.CORRECTED, at=datetime.now(UTC)
        )
        after = await store.text_search(["rollback"], corpus="nodes", node_type=NodeType.FACT)

        assert [node_id for node_id, _ in before] == [node_id for node_id, _ in after]
        assert before[0][1] == pytest.approx(after[0][1], rel=1e-9)

    async def test_text_search_finds_an_identifier_in_a_segment(self, store):
        """The other corpus, §1.1. Segments keep the raw text a paraphrased fact
        may have dropped, and they have no status to gate on."""
        segments = [
            Segment(source_id="d1", text=text, span_start=0, span_end=len(text))
            for text in self.TICKETS
        ]
        for segment in segments:
            await store.store_segment(segment)

        hits = await store.text_search(["JIRA-4417"], corpus="segments")

        assert [segment_id for segment_id, _ in hits] == [segments[0].id]

    async def test_exact_containment_outranks_scattered_cooccurrence(self, store):
        """R8: adjacency is evidence, and BM25 cannot see it.

        A conjunctive token match asks only whether all three of `jira`, `-` and
        `4417` are somewhere in the document — "JIRA - 4417" twice in a short
        note satisfies it, scores *higher* than the real ticket (more term
        frequency, fewer words to normalise by), and the full-text index has no
        phrase query to say otherwise. Containment of the original string is the
        only adjacency signal available, so it decides the order and the score
        decides ties within each half.
        """
        facts = await self._facts(
            store,
            [
                "Ticket JIRA-4417 was closed after the deployment rollback",
                "JIRA - 4417 JIRA - 4417 quick note",
                "The kitchen tap on floor two has been fixed",
                "Quarterly revenue exceeded the forecast",
                "A note about the weather this morning",
            ],
        )

        plain = dict(
            await store.text_search(["JIRA-4417"], corpus="nodes", node_type=NodeType.FACT)
        )
        verified = await store.text_search(
            ["JIRA-4417"],
            corpus="nodes",
            node_type=NodeType.FACT,
            verify_containment=True,
        )

        # Both are token matches, and on score alone the scattered one wins.
        assert plain[facts[1].id] > plain[facts[0].id]
        assert [node_id for node_id, _ in verified] == [facts[0].id, facts[1].id]

    async def test_a_longer_identifier_is_not_a_containment_match(self, store):
        """The other half of R8: token boundaries exclude what containment cannot.

        `JIRA-44170` *contains* the string `JIRA-4417`, so a containment scan on
        its own would return the wrong ticket. It is not a candidate: digit runs
        tokenize whole, so `44170` is not `4417` and the token match never offers
        it for checking. The two filters run in this order for that reason.
        """
        facts = await self._facts(
            store,
            [
                "Ticket JIRA-4417 was closed after the deployment rollback",
                "Ticket JIRA-44170 tracks the follow-up work",
                "The kitchen tap on floor two has been fixed",
                "Quarterly revenue exceeded the forecast",
                "A note about the weather this morning",
            ],
        )

        hits = await store.text_search(
            ["JIRA-4417"],
            corpus="nodes",
            node_type=NodeType.FACT,
            verify_containment=True,
        )

        assert [node_id for node_id, _ in hits] == [facts[0].id]

    async def test_text_search_without_terms_returns_nothing(self, store):
        await self._facts(store)
        assert await store.text_search([], corpus="nodes", node_type=NodeType.FACT) == []

    async def test_text_search_honours_k(self, store):
        await self._facts(
            store,
            [
                "alpha rollback one",
                "alpha rollback two",
                "beta note three",
                "gamma note four",
                "delta note five",
            ],
        )

        hits = await store.text_search(["rollback"], corpus="nodes", node_type=NodeType.FACT, k=1)

        assert len(hits) == 1


class TestNodesBySource:
    """The bridge a segment hit crosses to reach the graph.

    A node's `source_id` is the id of the segment it was extracted from, and
    until now nothing could walk that edge in bulk. The map's shape follows
    `get_edges_for` rather than `get_nodes`: a segment with no extracted nodes
    has an empty list, and callers iterate the map, so a missing key would
    silently skip a segment.
    """

    async def test_returns_the_nodes_extracted_from_each_segment(self, store):
        first = Segment(source_id="d1", text="one", span_start=0, span_end=3)
        second = Segment(source_id="d1", text="two", span_start=3, span_end=6)
        for segment in (first, second):
            await store.store_segment(segment)

        topic = Topic(content="a topic", source_id=first.id)
        fact = Fact(content="a fact", source_id=first.id)
        inference = Inference(content="an inference", source_id=second.id)
        for node in (topic, fact, inference):
            await store.store_node(node)

        by_source = await store.get_nodes_by_source([first.id, second.id])

        assert {n.id for n in by_source[first.id]} == {topic.id, fact.id}
        assert [n.id for n in by_source[second.id]] == [inference.id]

    async def test_every_requested_id_is_a_key(self, store):
        segment = Segment(source_id="d1", text="one", span_start=0, span_end=3)
        await store.store_segment(segment)

        by_source = await store.get_nodes_by_source([segment.id, "not-a-segment"])

        assert by_source[segment.id] == []
        assert by_source["not-a-segment"] == []

    async def test_repeated_ids_collapse_and_an_empty_request_is_empty(self, store):
        segment = Segment(source_id="d1", text="one", span_start=0, span_end=3)
        await store.store_segment(segment)
        fact = Fact(content="a fact", source_id=segment.id)
        await store.store_node(fact)

        assert await store.get_nodes_by_source([]) == {}
        repeated = await store.get_nodes_by_source([segment.id, segment.id])
        assert [n.id for n in repeated[segment.id]] == [fact.id]

    async def test_nodes_come_back_at_any_status(self, store):
        """The gate belongs to the caller, not here.

        R7 filters bridged nodes exactly as it filters direct lexical seeds — but
        it filters them *there*, so that the one rule lives in one place. A
        bridge that pre-filtered would make `status=CORRECTED` unreachable
        through it while the direct route still honoured it.
        """
        segment = Segment(source_id="d1", text="one", span_start=0, span_end=3)
        await store.store_segment(segment)
        retired = Fact(content="a retired fact", source_id=segment.id)
        await store.store_node(retired)
        await store.set_node_status_tx([retired], status=NodeStatus.CORRECTED, at=datetime.now(UTC))

        by_source = await store.get_nodes_by_source([segment.id])

        assert [n.id for n in by_source[segment.id]] == [retired.id]
        assert by_source[segment.id][0].status is NodeStatus.CORRECTED


class TestBatchedSegmentFetch:
    """Segments by their own id — the only thing a lexical hit knows about them.

    Every other route into the segment table goes through the document that
    contains it, which a hit over the segment corpus does not have.
    """

    async def test_returns_the_requested_segments(self, store):
        segments = [
            Segment(source_id="d1", text=f"segment {i}", span_start=i, span_end=i + 1)
            for i in range(3)
        ]
        for segment in segments:
            await store.store_segment(segment)

        found = await store.get_segments([segments[0].id, segments[2].id])

        assert set(found) == {segments[0].id, segments[2].id}
        assert found[segments[0].id].text == "segment 0"
        assert found[segments[2].id].source_id == "d1"

    async def test_unknown_ids_are_absent_rather_than_none(self, store):
        segment = Segment(source_id="d1", text="only", span_start=0, span_end=4)
        await store.store_segment(segment)

        found = await store.get_segments([segment.id, "not-a-segment"])

        assert set(found) == {segment.id}
        assert found.get("not-a-segment") is None

    async def test_repeated_ids_collapse_and_an_empty_request_is_empty(self, store):
        segment = Segment(source_id="d1", text="only", span_start=0, span_end=4)
        await store.store_segment(segment)

        assert await store.get_segments([]) == {}
        assert set(await store.get_segments([segment.id, segment.id])) == {segment.id}


class TestTimestampsAtAWholeSecond:
    """The divergence this fixture exists to catch, and nearly missed.

    SurrealDB stores timestamps as ISO strings. Comparing them as strings is
    chronologically correct only while every rendering has the same shape — and
    Pydantic omits the fractional part when it is exactly zero, so a row written
    at `…:41Z` sorted *after* a bound at `…:41.500000Z`, because `"Z" > "."`,
    and dropped out of a window it belonged in.

    **It survived because `datetime.now()` essentially never lands on a whole
    second**, so every other timestamp in this file is constructed by accident
    rather than on purpose. Fixed by comparing instants instead of spellings —
    `surrealdb_adapter.instant()` — and pinned here, because the next person to
    write a timestamp comparison will reach for `>=` first.
    """

    WHOLE = datetime(2026, 8, 23, 12, 0, 41, tzinfo=UTC)
    HALF_PAST = datetime(2026, 8, 23, 12, 0, 41, 500000, tzinfo=UTC)

    async def test_a_node_created_on_a_whole_second_existed_a_moment_later(self, store):
        node = Fact(content="x", source_id="s1", created_at=self.WHOLE)
        await store.store_node(node)

        found = await store.query_nodes(at_time=self.HALF_PAST)

        assert [n.id for n in found] == [node.id]

    async def test_a_node_retired_on_a_whole_second_is_gone_a_moment_later(self, store):
        """The other direction, and the one that reads as *history was rewritten*
        rather than *a node is missing*."""
        node = Fact(
            content="x",
            source_id="s1",
            created_at=self.WHOLE - timedelta(days=1),
        )
        await store.store_node(node)
        await store.set_node_status_tx([node], status=NodeStatus.CORRECTED, at=self.WHOLE)

        found = await store.query_nodes(at_time=self.HALF_PAST)

        assert found == []

    async def test_a_lifecycle_window_sees_a_whole_second_retirement(self, store):
        """`query_changes` reads the episodes rather than `superseded_at`, and
        compares the same way."""
        node = Fact(
            content="x",
            source_id="s1",
            created_at=self.WHOLE - timedelta(days=1),
        )
        await store.store_node(node)
        await store.set_node_status_tx([node], status=NodeStatus.CORRECTED, at=self.WHOLE)

        changed = await store.query_changes(
            start=self.WHOLE - timedelta(seconds=1),
            end=self.WHOLE + timedelta(seconds=1),
        )

        assert [n.id for n in changed] == [node.id]

    async def test_a_fractional_timestamp_is_unaffected(self, store):
        """The control. Nothing was ever wrong with the comparison itself — only
        with two renderings of it, which is why this looked fine for months."""
        node = Fact(
            content="x",
            source_id="s1",
            created_at=self.WHOLE.replace(microsecond=1),
        )
        await store.store_node(node)

        found = await store.query_nodes(at_time=self.HALF_PAST)

        assert [n.id for n in found] == [node.id]


# Whole seconds on purpose: the case a text comparison of timestamps gets wrong.
BORN = datetime(2026, 4, 1, 9, 0, 0, tzinfo=UTC)
RETIRED = datetime(2026, 4, 10, 9, 0, 0, tzinfo=UTC)
RESTORED = datetime(2026, 4, 20, 9, 0, 0, tzinfo=UTC)
RETIRED_AGAIN = datetime(2026, 4, 30, 9, 0, 0, tzinfo=UTC)


def _april(day: int) -> datetime:
    return datetime(2026, 4, day, 12, 0, tzinfo=UTC)


async def _active_ids(store, at: datetime, node_type: NodeType | None = None) -> set[str]:
    return {n.id for n in await store.query_nodes(at_time=at, node_type=node_type)}


async def _set_status(store, node_id: str, status: NodeStatus, at: datetime) -> None:
    node = await store.get_node(node_id)
    await store.set_node_status_tx([node], status=status, at=at)


class TestTheActiveSetAtAnInstant:
    """`query_nodes(at_time=...)` reads every spell a node spent out of the
    active set. The current `(status, superseded_at)` pair holds only the last
    one, and a return clears it, so a node retired and brought back used to be
    reported active through the spell it spent retired."""

    async def test_a_node_created_after_the_instant_is_absent(self, store):
        node = Fact(content="x", source_id="s1", created_at=RESTORED)
        await store.store_node(node)

        assert await _active_ids(store, _april(15)) == set()
        assert await _active_ids(store, _april(25)) == {node.id}

    async def test_a_node_retired_and_never_restored_is_absent_from_then_on(self, store):
        node = Fact(content="x", source_id="s1", created_at=BORN)
        await store.store_node(node)
        await _set_status(store, node.id, NodeStatus.HISTORICAL, RETIRED)

        assert await _active_ids(store, _april(5)) == {node.id}
        assert await _active_ids(store, RETIRED) == set()
        assert await _active_ids(store, _april(25)) == set()

    async def test_a_restored_node_is_absent_while_it_was_retired(self, store):
        node = Fact(content="x", source_id="s1", created_at=BORN)
        await store.store_node(node)
        await _set_status(store, node.id, NodeStatus.HISTORICAL, RETIRED)
        await _set_status(store, node.id, NodeStatus.ACTIVE, RESTORED)

        assert await _active_ids(store, _april(5)) == {node.id}
        assert await _active_ids(store, _april(15)) == set()
        assert await _active_ids(store, RESTORED) == {node.id}
        assert await _active_ids(store, _april(25)) == {node.id}

    async def test_a_second_retirement_does_not_hide_the_first(self, store):
        node = Fact(content="x", source_id="s1", created_at=BORN)
        await store.store_node(node)
        await _set_status(store, node.id, NodeStatus.HISTORICAL, RETIRED)
        await _set_status(store, node.id, NodeStatus.ACTIVE, RESTORED)
        await _set_status(store, node.id, NodeStatus.ARCHIVED, RETIRED_AGAIN)

        assert await _active_ids(store, _april(5)) == {node.id}
        assert await _active_ids(store, _april(15)) == set()
        assert await _active_ids(store, _april(25)) == {node.id}
        assert await _active_ids(store, RETIRED_AGAIN + timedelta(hours=1)) == set()

    async def test_a_retirement_from_before_episodes_existed_still_counts(self, store):
        """No episode: only the status and `superseded_at`, as old graphs hold."""
        node = Fact(
            content="x",
            source_id="s1",
            created_at=BORN,
            status=NodeStatus.SUPERSEDED,
            superseded_at=RETIRED,
        )
        await store.store_node(node)

        assert (await store.get_node(node.id)).lifecycle == []
        assert await _active_ids(store, _april(5)) == {node.id}
        assert await _active_ids(store, _april(15)) == set()

    async def test_the_node_type_still_narrows_it(self, store):
        fact = Fact(content="x", source_id="s1", created_at=BORN)
        topic = Topic(content="t", source_id="s1", created_at=BORN)
        for node in (fact, topic):
            await store.store_node(node)
            await _set_status(store, node.id, NodeStatus.HISTORICAL, RETIRED)
            await _set_status(store, node.id, NodeStatus.ACTIVE, RESTORED)

        assert await _active_ids(store, _april(15), NodeType.FACT) == set()
        assert await _active_ids(store, _april(25), NodeType.FACT) == {fact.id}
        assert await _active_ids(store, _april(25), NodeType.TOPIC) == {topic.id}


AT = datetime(2026, 9, 12, 12, 0, tzinfo=UTC)
JUDGE = JudgeRef(agent_id="k1", digest="d1")


class TestRetirementRoundTrips:
    """The trail is a list of dated objects on the agent row, and an open
    episode is one with no `reinstated_at` at all — the shape SurrealDB stores
    as an absent key. A backend that read absence back as anything but `None`
    would report a retired judge as serving, which is the whole switch."""

    async def test_an_open_episode_reads_back_open(self, store):
        await store.upsert_agent(retired(Agent(id="k1", name="Opus 5"), AT))

        stored = await store.get_agent("k1")

        assert is_retired(stored)
        assert retired_at(stored) == AT

    async def test_a_closed_episode_keeps_both_dates(self, store):
        later = AT + timedelta(days=3)
        await store.upsert_agent(reinstated(retired(Agent(id="k1"), AT), later))

        stored = await store.get_agent("k1")

        assert not is_retired(stored)
        assert [(e.retired_at, e.reinstated_at) for e in stored.retirements] == [(AT, later)]

    async def test_a_record_written_before_retirement_existed_has_an_empty_trail(self, store):
        await store.upsert_agent(Agent(id="k1", name="Opus 5"))

        stored = await store.get_agent("k1")

        assert stored.retirements == []
        assert not is_retired(stored)


class TestDeletingAnAgentRecord:
    """The one hard delete on the protocol. Gated outside it, so the backends
    only have to agree that it removes the row and tolerates a missing one."""

    async def test_the_record_goes(self, store):
        await store.upsert_agent(Agent(id="k1", name="Opus 5"))

        await store.delete_agent("k1")

        assert await store.get_agent("k1") is None
        assert await store.list_agents() == []

    async def test_deleting_one_leaves_the_others(self, store):
        await store.upsert_agent(Agent(id="k1", name="One"))
        await store.upsert_agent(Agent(id="k2", name="Two"))

        await store.delete_agent("k1")

        assert [a.id for a in await store.list_agents()] == ["k2"]

    async def test_deleting_what_is_not_there_is_a_no_op(self, store):
        await store.delete_agent("never-existed")
        assert await store.list_agents() == []


class TestWhatStillNamesAJudge:
    """The scan behind `epimemer agents delete`, and it has to find a key
    wherever a `JudgeRef` can sit. A count that missed one would let the command
    delete a record some row still points at, leaving an id nothing resolves to
    a name — which is exactly what retirement exists to avoid."""

    async def test_a_judge_nothing_names_is_unused(self, store):
        assert judge_is_unused(await store.judge_usage(["k1"]))

    async def test_no_keys_is_zero_rather_than_everything(self, store):
        await store.record_decision(
            DecisionRecord(kind=DecisionKind.MERGE, subject_ids=["n1"], judged_by=JUDGE)
        )
        assert await store.judge_usage([]) == JudgeUsage()

    async def test_a_journal_row_counts(self, store):
        await store.record_decision(
            DecisionRecord(kind=DecisionKind.MERGE, subject_ids=["n1"], judged_by=JUDGE)
        )

        usage = await store.judge_usage(["k1"])

        assert usage.decisions == 1
        assert (usage.nodes, usage.edges, usage.relations) == (0, 0, 0)

    async def test_a_node_the_judge_wrote_counts(self, store):
        await store.store_node(Fact(content="x", source_id="s1", judged_by=JUDGE))
        assert (await store.judge_usage(["k1"])).nodes == 1

    async def test_a_node_whose_importance_the_judge_rated_counts(self, store):
        await store.store_node(
            Fact(
                content="x",
                source_id="s1",
                value=ValueSignal(importance_judged_by=JUDGE),
            )
        )
        assert (await store.judge_usage(["k1"])).nodes == 1

    async def test_a_node_the_judge_retired_counts(self, store):
        node = Fact(content="x", source_id="s1")
        await store.store_node(node)
        await store.set_node_status_tx([node], status=NodeStatus.CORRECTED, at=AT, judge=JUDGE)

        assert (await store.judge_usage(["k1"])).nodes == 1

    async def test_a_node_naming_the_judge_twice_counts_once(self, store):
        await store.store_node(
            Fact(
                content="x",
                source_id="s1",
                judged_by=JUDGE,
                value=ValueSignal(importance_judged_by=JUDGE),
            )
        )
        assert (await store.judge_usage(["k1"])).nodes == 1

    async def test_every_node_table_is_scanned(self, store):
        await store.store_node(Topic(content="t", judged_by=JUDGE))
        await store.store_node(Fact(content="f", source_id="s1", judged_by=JUDGE))
        await store.store_node(Inference(content="i", source_id="s1", judged_by=JUDGE))

        assert (await store.judge_usage(["k1"])).nodes == 3

    async def test_an_edge_counts(self, store):
        await store.store_edge(
            NodeEdge(src_id="a", dst_id="b", type=EdgeType.SUPPORTS, judged_by=JUDGE)
        )
        assert (await store.judge_usage(["k1"])).edges == 1

    async def test_a_coined_relation_label_counts(self, store):
        await store.store_relation_label(RelationLabel(name="reports-to", judged_by=JUDGE))
        assert (await store.judge_usage(["k1"])).relations == 1

    async def test_a_relation_verdict_counts(self, store):
        await store.record_relation_verdict(
            RelationVerdict(
                label_ids=["l1", "l2"],
                verdict="distinct",
                because="different things",
                judged_by=JUDGE,
            )
        )
        assert (await store.judge_usage(["k1"])).relations == 1

    async def test_another_judges_work_is_not_counted(self, store):
        other = JudgeRef(agent_id="k2", digest="d1")
        await store.store_node(Fact(content="x", source_id="s1", judged_by=other))
        await store.store_edge(
            NodeEdge(src_id="a", dst_id="b", type=EdgeType.SUPPORTS, judged_by=other)
        )
        await store.record_decision(
            DecisionRecord(kind=DecisionKind.MERGE, subject_ids=["n1"], judged_by=other)
        )

        assert judge_is_unused(await store.judge_usage(["k1"]))

    async def test_a_row_with_no_judge_at_all_is_not_counted(self, store):
        await store.store_node(Fact(content="x", source_id="s1"))
        await store.store_edge(NodeEdge(src_id="a", dst_id="b", type=EdgeType.SUPPORTS))
        await store.record_decision(DecisionRecord(kind=DecisionKind.MERGE, subject_ids=["n1"]))

        assert judge_is_unused(await store.judge_usage(["k1"]))

    async def test_the_scan_covers_every_key_a_consolidated_judge_answers_for(self, store):
        """Consolidating rewrites no rows, so *this judge* is a set of keys and
        a scan over the current one alone would report the absorbed judge's
        history as nobody's."""
        await store.store_node(
            Fact(content="x", source_id="s1", judged_by=JudgeRef(agent_id="old", digest="d"))
        )

        assert judge_is_unused(await store.judge_usage(["k1"]))
        assert (await store.judge_usage(["k1", "old"])).nodes == 1


class TestWholeSectionReads:
    """The reads export needs, which nothing else in the system asks for.

    Each one is the only route to its whole table: a document without its id or
    its source name, a segment whose document has gone, an edge whose src is a
    document rather than a node. A backend that answered any of them from a
    partial index would restore a smaller graph than it exported.
    """

    async def test_every_document_comes_back(self, store):
        await store.store_document(RawDocument(id="d1", content="one", source="one.md"))
        await store.store_document(RawDocument(id="d2", content="two"))

        assert {d.id for d in await store.query_documents()} == {"d1", "d2"}

    async def test_documents_are_empty_on_a_fresh_graph(self, store):
        assert list(await store.query_documents()) == []

    async def test_every_segment_comes_back_including_an_orphan(self, store):
        await store.store_segment(
            Segment(id="s1", source_id="d1", text="one", span_start=0, span_end=3)
        )
        await store.store_segment(
            Segment(id="s2", source_id="gone", text="two", span_start=0, span_end=3)
        )

        assert {s.id for s in await store.query_segments()} == {"s1", "s2"}

    async def test_every_edge_comes_back_whole(self, store):
        await store.store_edge(
            NodeEdge(
                id="e1",
                src_id="n1",
                dst_id="n2",
                type=EdgeType.RELATED,
                label="reports_to",
                kind="attribution",
                weight=0.5,
                metadata={"note": "kept"},
            )
        )
        await store.store_edge(
            NodeEdge(id="e2", src_id="n1", dst_id="d1", type=EdgeType.SOURCED_FROM)
        )

        edges = {edge.id: edge for edge in await store.query_edges()}

        assert set(edges) == {"e1", "e2"}
        assert edges["e1"].label == "reports_to"
        assert edges["e1"].kind == "attribution"
        assert edges["e1"].weight == 0.5
        assert edges["e1"].metadata == {"note": "kept"}


class TestTheReflectCounterCanBeSetOutright:
    """Import restores a count it read from a bundle; nothing else asserts one."""

    async def test_it_lands_on_the_number_given(self, store):
        await store.set_reflect_counter(17)
        assert await store.get_reflect_counter() == 17

    async def test_zero_is_a_number_like_any_other(self, store):
        await store.bump_reflect_counter()
        await store.set_reflect_counter(0)
        assert await store.get_reflect_counter() == 0

    async def test_a_bump_carries_on_from_where_it_was_set(self, store):
        await store.set_reflect_counter(4)
        assert await store.bump_reflect_counter() == 5

    @pytest.mark.parametrize("bad", [-1, -(2**63), MAX_COUNTER + 1, True])
    async def test_out_of_range_values_are_refused(self, store, bad):
        await store.set_reflect_counter(3)
        await store.set_reflect_round(2)
        await store.set_backup_counter(5)

        with pytest.raises(ValueError):
            await store.set_reflect_counter(bad)
        with pytest.raises(ValueError):
            await store.set_reflect_round(bad)
        with pytest.raises(ValueError):
            await store.set_backup_counter(bad)

        assert await store.get_reflect_counter() == 3
        assert await store.get_reflect_round() == 2
        assert await store.get_backup_counter() == 5

    async def test_bumping_at_64_bit_ceiling_raises_without_corruption(self, store):
        await store.set_reflect_counter(MAX_COUNTER)
        with pytest.raises(OverflowError):
            await store.bump_reflect_counter()
        assert await store.get_reflect_counter() == MAX_COUNTER

        await store.set_backup_counter(MAX_COUNTER)
        with pytest.raises(OverflowError):
            await store.bump_backup_counter()
        assert await store.get_backup_counter() == MAX_COUNTER

        await store.set_reflect_round(MAX_COUNTER)
        await store.set_reflect_counter(1)
        with pytest.raises(OverflowError):
            await store.complete_reflect_round()
        assert await store.get_reflect_round() == MAX_COUNTER
        assert await store.get_reflect_counter() == 1


class TestTheReflectRound:
    """The clock deferrals are measured on. Graph state like the reflect counter,
    and on SurrealDB a field on the same record, so it must never share a value
    with the counter or the threshold beside it."""

    async def test_an_unused_graph_reads_zero(self, store):
        assert await store.get_reflect_round() == 0

    async def test_it_lands_on_the_number_given(self, store):
        await store.set_reflect_round(12)
        assert await store.get_reflect_round() == 12

        await store.set_reflect_round(0)
        assert await store.get_reflect_round() == 0

    async def test_the_counter_beside_it_moves_alone(self, store):
        await store.bump_reflect_counter()
        await store.set_reflect_threshold_override(4)
        await store.set_reflect_round(3)

        await store.set_reflect_counter(0)
        assert await store.get_reflect_round() == 3
        assert await store.get_reflect_threshold_override() == 4

    async def test_each_graph_keeps_its_own(self, store):
        original = store.current_database
        await store.set_reflect_round(5)

        await store.switch_database("other_graph")
        assert await store.get_reflect_round() == 0
        await store.set_reflect_round(1)

        await store.switch_database(original)
        assert await store.get_reflect_round() == 5


class TestCompletingAReflect:
    """The counter and the round move together, in one step, on every backend:
    zeroed, and one round added only when the counter was above zero."""

    async def test_an_untouched_graph_clears_nothing_and_adds_no_round(self, store):
        completion = await store.complete_reflect_round()

        assert (completion.stores_cleared, completion.reflect_round) == (0, 0)
        assert await store.get_reflect_round() == 0

    async def test_stores_since_the_last_reflect_make_a_round(self, store):
        await store.bump_reflect_counter()
        await store.bump_reflect_counter()

        completion = await store.complete_reflect_round()

        assert (completion.stores_cleared, completion.reflect_round) == (2, 1)
        assert await store.get_reflect_counter() == 0
        assert await store.get_reflect_round() == 1

    async def test_a_second_completion_with_nothing_stored_adds_none(self, store):
        await store.bump_reflect_counter()
        await store.complete_reflect_round()

        completion = await store.complete_reflect_round()

        assert (completion.stores_cleared, completion.reflect_round) == (0, 1)

    async def test_it_carries_on_from_a_restored_round(self, store):
        await store.set_reflect_round(7)
        await store.bump_reflect_counter()

        completion = await store.complete_reflect_round()

        assert completion.reflect_round == 8
        assert await store.get_reflect_round() == 8

    async def test_the_settings_beside_them_are_untouched(self, store):
        await store.set_reflect_threshold_override(4)
        await store.bump_backup_counter()
        await store.bump_reflect_counter()

        await store.complete_reflect_round()

        assert await store.get_reflect_threshold_override() == 4
        assert await store.get_backup_counter() == 1

    async def test_two_completions_at_once_add_one_round(self, store):
        """Two reflects closing together on one connection: one clears the
        stores and makes the round, the other finds nothing to clear."""
        import asyncio

        for _ in range(3):
            await store.bump_reflect_counter()

        first, second = await asyncio.gather(
            store.complete_reflect_round(), store.complete_reflect_round()
        )

        assert sorted([first.stores_cleared, second.stores_cleared]) == [0, 3]
        assert (first.reflect_round, second.reflect_round) == (1, 1)
        assert await store.get_reflect_round() == 1

    async def test_each_graph_completes_its_own(self, store):
        original = store.current_database
        await store.bump_reflect_counter()

        await store.switch_database("other_graph")
        completion = await store.complete_reflect_round()
        assert (completion.stores_cleared, completion.reflect_round) == (0, 0)

        await store.switch_database(original)
        assert (await store.complete_reflect_round()).reflect_round == 1


class TestDeferralOverrides:
    """A graph's own deferral settings, stored whole on every backend."""

    async def test_a_graph_never_configured_overrides_nothing(self, store):
        assert await store.get_deferral_overrides() == DeferralOverrides()

    async def test_set_then_read_back(self, store):
        await store.set_deferral_overrides(DeferralOverrides(first_wait=3, cap=12))
        assert await store.get_deferral_overrides() == DeferralOverrides(first_wait=3, cap=12)

    async def test_a_none_field_clears_that_override_alone(self, store):
        await store.set_deferral_overrides(DeferralOverrides(first_wait=3, cap=12))
        await store.set_deferral_overrides(DeferralOverrides(cap=12))

        assert await store.get_deferral_overrides() == DeferralOverrides(cap=12)

    async def test_the_merge_overrides_beside_them_are_untouched(self, store):
        await store.set_merge_overrides(MergeOverrides(undo_depth=4))
        await store.set_deferral_overrides(DeferralOverrides(first_wait=5))
        await store.set_deferral_overrides(DeferralOverrides())

        assert await store.get_merge_overrides() == MergeOverrides(undo_depth=4)
        assert await store.get_deferral_overrides() == DeferralOverrides()

    async def test_each_graph_keeps_its_own(self, store):
        original = store.current_database
        await store.set_deferral_overrides(DeferralOverrides(first_wait=6))

        await store.switch_database("other_graph")
        assert await store.get_deferral_overrides() == DeferralOverrides()

        await store.switch_database(original)
        assert await store.get_deferral_overrides() == DeferralOverrides(first_wait=6)


class TestADeferralRowKeepsItsRound:
    """`at_round` is part of a deferral verdict, and every backend stores the
    whole row, so it comes back from both reads with no migration."""

    async def test_the_round_survives_both_reads(self, store):
        row = DecisionRecord(
            kind=DecisionKind.DEFERRAL,
            subject_ids=["fact-1"],
            certainty_basis="Not yet.",
            at_round=7,
        )
        await store.record_decision(row)

        assert (await store.get_decision(row.id)).at_round == 7
        found = await store.query_decisions(kinds=[DecisionKind.DEFERRAL], subject_ids=["fact-1"])
        assert [(d.id, d.at_round) for d in found] == [(row.id, 7)]

    async def test_a_row_written_without_one_reads_back_without_one(self, store):
        row = DecisionRecord(kind=DecisionKind.RETENTION, subject_ids=["fact-1"])
        await store.record_decision(row)

        assert (await store.get_decision(row.id)).at_round is None


class TestVerbatimWrites:
    """What `write_verbatim_tx` promises: the record that went in comes back.

    Import cannot go through the ordinary writers, because three of them derive
    something. Each test here names the one that would have moved.
    """

    async def test_a_journal_row_keeps_its_id_and_its_instant(self, store):
        record = DecisionRecord(
            id="decision-1",
            kind=DecisionKind.MERGE,
            subject_ids=["n1"],
            judged_by=JUDGE,
            decided_at=AT,
        )
        await store.write_verbatim_tx(decisions=[record])

        stored = await store.get_decision("decision-1")
        assert stored is not None
        assert stored.decided_at == AT
        assert stored.judged_by == JUDGE

    async def test_a_relation_label_keeps_the_id_it_arrived_with(self, store):
        """`store_relation_label` merges against whatever is recorded under
        `(name, kind)` and would hand back that record's id instead."""
        await store.write_verbatim_tx(
            relation_labels=[
                RelationLabel(id="label-1", name="reports_to", kind="relationship", description="x")
            ]
        )

        stored = await store.get_relation_label("reports_to", "relationship")
        assert stored is not None
        assert stored.id == "label-1"
        assert stored.description == "x"

    async def test_an_agent_keeps_its_last_seen_stamp(self, store):
        await store.write_verbatim_tx(agents=[Agent(id="k9", name="Restored", last_seen_at=AT)])

        stored = await store.get_agent("k9")
        assert stored is not None
        assert stored.last_seen_at == AT

    async def test_every_section_lands_in_one_call(self, store):
        await store.write_verbatim_tx(
            documents=[RawDocument(id="d1", content="one")],
            segments=[Segment(id="s1", source_id="d1", text="one", span_start=0, span_end=3)],
            nodes=[
                Topic(id="t1", content="Weather"),
                Fact(id="f1", content="It rained", source_id="s1"),
                Inference(id="i1", content="It was wet", source_id="s1"),
            ],
            edges=[NodeEdge(id="e1", src_id="f1", dst_id="t1", type=EdgeType.TAGGED_WITH_TOPIC)],
            embeddings=[EmbeddingRecord(id="emb1", item_id="t1", model_id="m", vector=[0.5, 0.25])],
            timelines=[
                Timeline(id="tl1", name="TL", timepoints=[Timepoint(id="tp1", label="then")])
            ],
            metacontexts=[Metacontext(id="mc1", content="The Real")],
            relation_labels=[RelationLabel(id="rl1", name="caused_by", kind="relationship")],
            relation_verdicts=[
                RelationVerdict(id="v1", label_ids=["rl1", "rl2"], verdict="distinct", because="no")
            ],
            decisions=[DecisionRecord(id="dec1", kind=DecisionKind.INGEST, subject_ids=["f1"])],
            agents=[Agent(id="k1", name="Judge")],
        )

        assert (await store.get_document("d1")) is not None
        assert set((await store.get_segments(["s1"])).keys()) == {"s1"}
        assert set((await store.get_nodes(["t1", "f1", "i1"])).keys()) == {"t1", "f1", "i1"}
        assert [e.id for e in await store.query_edges()] == ["e1"]
        assert [e.vector for e in await store.get_embeddings_for_item("t1")] == [[0.5, 0.25]]
        assert [t.id for t in await store.query_timelines()] == ["tl1"]
        assert [m.id for m in await store.query_metacontexts()] == ["mc1"]
        assert [r.id for r in await store.query_relation_labels()] == ["rl1"]
        assert [v.id for v in await store.query_relation_verdicts()] == ["v1"]
        assert [d.id for d in await store.query_decisions()] == ["dec1"]
        assert [a.id for a in await store.list_agents()] == ["k1"]

    async def test_an_empty_call_writes_nothing_and_does_not_raise(self, store):
        await store.write_verbatim_tx()
        assert list(await store.query_edges()) == []

    async def test_the_edge_index_is_maintained(self, store):
        """The in-memory backend keeps endpoint indexes beside the edge table,
        and a write path that skipped them would leave an edge nothing finds."""
        await store.write_verbatim_tx(
            edges=[NodeEdge(id="e1", src_id="a", dst_id="b", type=EdgeType.SUPPORTS)]
        )

        assert [e.id for e in await store.get_edges_from("a")] == ["e1"]
        assert [e.id for e in await store.get_edges_to("b")] == ["e1"]


class TestJudgeConfirmations:
    """The seats a judge was confirmed in: per graph, round-tripped exactly."""

    def _confirmation(self, session_id: str, at: datetime) -> JudgeConfirmation:
        return JudgeConfirmation(
            session_id=session_id,
            agent_id="critic",
            client_name="claude-code",
            client_version=None,
            model="claude-opus-5-5",
            confirmed_at=at,
        )

    async def test_a_fresh_graph_has_none(self, store):
        assert await store.get_judge_confirmations() == []

    async def test_round_trip_keeps_every_field_and_the_instant(self, store):
        at = datetime(2026, 9, 28, 9, 30, 15, 123456, tzinfo=UTC)
        written = [
            self._confirmation("conv-1", at),
            self._confirmation("conv-2", at + timedelta(hours=1)),
        ]
        await store.set_judge_confirmations(written)

        read = await store.get_judge_confirmations()
        assert read == written
        assert read[0].confirmed_at == at

    async def test_set_replaces_the_list(self, store):
        at = datetime(2026, 9, 28, tzinfo=UTC)
        await store.set_judge_confirmations([self._confirmation("conv-1", at)])
        await store.set_judge_confirmations([self._confirmation("conv-2", at)])

        assert [c.session_id for c in await store.get_judge_confirmations()] == ["conv-2"]

    async def test_confirmations_are_per_graph(self, store):
        at = datetime(2026, 9, 28, tzinfo=UTC)
        await store.set_judge_confirmations([self._confirmation("conv-1", at)])
        await store.switch_database("parity_other_graph")

        assert await store.get_judge_confirmations() == []

    async def test_they_do_not_disturb_the_approved_list(self, store):
        await store.set_approved_agent_ids(["critic"])
        await store.set_judge_confirmations(
            [self._confirmation("conv-1", datetime(2026, 9, 28, tzinfo=UTC))]
        )

        assert await store.get_approved_agent_ids() == ["critic"]


class TestResegmentTx:
    """The tenth transaction boundary: a document's passages replaced, if
    nothing cites them, with the cut they made kept in the document's history.

    The check is the point. Done in one call and the replacement in the next, a
    decomposition could land between them and leave claims citing passages that
    no longer exist; so every backend has to refuse inside the transaction, and
    a refusal has to leave everything as it was.
    """

    CONTENT = "First passage about the harbour. Second passage about the toll."
    AT = datetime(2026, 10, 8, 12, 0, tzinfo=UTC)
    JUDGE = JudgeRef(agent_id="cutter", digest="d1")

    async def _document(self, store) -> tuple[RawDocument, Segment]:
        """A document cut by rule into one passage, as `segment` leaves it."""
        doc = RawDocument(
            id="doc-recut",
            content=self.CONTENT,
            metadata={"channel": "minutes", "segmentation": cut_record("paragraph", 1)},
        )
        whole = Segment(
            id="seg-whole",
            source_id=doc.id,
            text=self.CONTENT,
            span_start=0,
            span_end=len(self.CONTENT),
        )
        await store.store_document(doc)
        await store.store_segment(whole)
        return doc, whole

    def _halves(self, document_id: str = "doc-recut") -> list[Segment]:
        split = self.CONTENT.index("Second")
        return [
            Segment(
                id="seg-first",
                source_id=document_id,
                text=self.CONTENT[: split - 1],
                span_start=0,
                span_end=split - 1,
            ),
            Segment(
                id="seg-second",
                source_id=document_id,
                text=self.CONTENT[split:],
                span_start=split,
                span_end=len(self.CONTENT),
            ),
        ]

    def _recut(self, doc: RawDocument, judge: JudgeRef | None = None) -> dict:
        return recut_record(
            doc.metadata["segmentation"], replaced=1, passages=2, at=self.AT, judge=judge
        )

    async def _unchanged(self, store, doc: RawDocument, whole: Segment) -> None:
        stored = await store.get_segments_for_document(doc.id)
        assert [s.id for s in stored] == [whole.id]
        got = await store.get_document(doc.id)
        assert got.metadata == doc.metadata

    async def test_the_passages_and_the_history_change_together(self, store):
        doc, whole = await self._document(store)

        replaced = await store.resegment_tx(
            doc.id, self._halves(), segmentation=self._recut(doc, self.JUDGE)
        )

        assert replaced == 1
        stored = await store.get_segments_for_document(doc.id)
        assert sorted(s.id for s in stored) == ["seg-first", "seg-second"]
        assert await store.get_segments([whole.id]) == {}
        got = await store.get_document(doc.id)
        assert got.metadata["segmentation"] == {
            "strategy": "agent",
            "passages": 2,
            "history": [
                {
                    "strategy": "paragraph",
                    "passages": 1,
                    "replaced_at": self.AT.isoformat(),
                    "replaced_by": {"agent_id": "cutter", "digest": "d1"},
                }
            ],
        }
        assert got.metadata["channel"] == "minutes"
        assert got.content == self.CONTENT

    async def test_no_judge_reads_back_as_an_absent_key(self, store):
        """None-valued keys are dropped on the way in, on every backend, so a
        re-cut nobody claimed carries no `replaced_by` rather than a null."""
        doc, _ = await self._document(store)

        await store.resegment_tx(doc.id, self._halves(), segmentation=self._recut(doc))

        (entry,) = (await store.get_document(doc.id)).metadata["segmentation"]["history"]
        assert "replaced_by" not in entry

    async def test_refused_with_the_count_of_citing_nodes(self, store):
        """Any status counts: a retired claim still names the passage it came from."""
        doc, whole = await self._document(store)
        await store.store_node(Fact(id="f-live", content="The harbour", source_id=whole.id))
        await store.store_node(
            Fact(
                id="f-retired",
                content="The toll",
                source_id=whole.id,
                status=NodeStatus.HISTORICAL,
            )
        )
        await store.store_node(Topic(id="t-elsewhere", content="Tolls", source_id="seg-other"))

        with pytest.raises(PassagesCited) as refused:
            await store.resegment_tx(doc.id, self._halves(), segmentation=self._recut(doc))

        assert refused.value.citing == 2
        assert refused.value.document_id == doc.id
        await self._unchanged(store, doc, whole)

    async def test_a_missing_document_changes_nothing(self, store):
        stray = Segment(id="seg-stray", source_id="doc-gone", text="x", span_start=0, span_end=1)

        with pytest.raises(KeyError):
            await store.resegment_tx(
                "doc-gone",
                [stray],
                segmentation={"strategy": "agent", "passages": 1, "history": []},
            )

        assert await store.get_segments(["seg-stray"]) == {}

    async def test_a_passage_of_another_document_is_refused_before_any_write(self, store):
        doc, whole = await self._document(store)

        with pytest.raises(ValueError, match="doc-other"):
            await store.resegment_tx(
                doc.id, self._halves("doc-other"), segmentation=self._recut(doc)
            )

        await self._unchanged(store, doc, whole)

    async def test_an_id_already_stored_elsewhere_changes_nothing(self, store):
        """Insert-only: a new passage reusing an id another document holds is a
        caller error, and the delete before it is rolled back with it."""
        doc, whole = await self._document(store)
        other = Segment(id="seg-first", source_id="doc-x", text="other", span_start=0, span_end=5)
        await store.store_segment(other)

        with pytest.raises(Exception):  # noqa: B017 - each backend refuses in its own words
            await store.resegment_tx(doc.id, self._halves(), segmentation=self._recut(doc))

        await self._unchanged(store, doc, whole)
        assert (await store.get_segments(["seg-first"]))["seg-first"].source_id == "doc-x"

    async def test_other_documents_passages_are_left_alone(self, store):
        doc, _ = await self._document(store)
        neighbour = Segment(
            id="seg-neighbour", source_id="doc-x", text="neighbour", span_start=0, span_end=9
        )
        await store.store_segment(neighbour)

        await store.resegment_tx(doc.id, self._halves(), segmentation=self._recut(doc))

        assert [s.id for s in await store.get_segments_for_document("doc-x")] == [neighbour.id]

    async def test_the_lexical_arm_no_longer_finds_a_replaced_passage(self, store):
        doc, whole = await self._document(store)
        # Passages of other documents, so the term is rare enough in the corpus
        # for BM25 to score it above zero.
        for i, text in enumerate(["The mill by the river.", "A fair in May.", "Rents rose."]):
            await store.store_segment(
                Segment(source_id="doc-x", text=text, span_start=i, span_end=i + len(text))
            )
        before = await store.text_search(["harbour"], corpus="segments")
        assert [hit for hit, _ in before] == [whole.id]

        await store.resegment_tx(doc.id, self._halves(), segmentation=self._recut(doc))

        after = await store.text_search(["harbour"], corpus="segments")
        assert [hit for hit, _ in after] == ["seg-first"]

    @pytest.mark.xfail(
        strict=True,
        raises=pytest.fail.Exception,
        reason=(
            "Open: 'A decomposition can land after a re-cut deleted the passages it "
            "cites' in dev-docs/ISSUES.md. write_batch_tx does not check that a "
            "node's source passage still exists, so this write lands on every backend."
        ),
    )
    async def test_write_batch_tx_refuses_a_node_citing_a_deleted_passage(self, store):
        """The other order from the refusal above: a decomposition that read the
        passages before the re-cut and writes after it. The refusal's type is
        not decided yet, so any exception counts, and the batch must leave
        nothing behind."""
        doc, whole = await self._document(store)
        await store.resegment_tx(doc.id, self._halves(), segmentation=self._recut(doc))
        assert await store.get_segments([whole.id]) == {}

        stranded = Fact(id="f-stranded", content="The harbour", source_id=whole.id)
        with pytest.raises(Exception):  # noqa: B017 - the refusal's type is the issue's to decide
            await store.write_batch_tx(nodes=[stranded])

        assert await store.get_node(stranded.id) is None


class TestRelationVerdictsFor:
    """`relation_verdicts_for` orders by `decided_at` descending across every backend."""

    async def test_orders_whole_second_and_fractional_timestamps_by_instant(self, store):
        # Written out of chronological order with a whole-second timestamp between
        # earlier and later fractional-microsecond instants. Text comparison puts
        # "...:00Z" after "...:00.500000Z" because "Z" > ".".
        whole = datetime(2026, 6, 1, 12, 0, 0, tzinfo=UTC)
        frac_later = datetime(2026, 6, 1, 12, 0, 0, 500000, tzinfo=UTC)
        earlier = datetime(2026, 6, 1, 11, 59, 59, 999999, tzinfo=UTC)
        latest = datetime(2026, 6, 1, 12, 0, 1, tzinfo=UTC)

        for vid, ts in (
            ("v-frac", frac_later),
            ("v-whole", whole),
            ("v-latest", latest),
            ("v-earlier", earlier),
        ):
            await store.record_relation_verdict(
                RelationVerdict(
                    id=vid,
                    label_ids=["lbl-a", "lbl-b"],
                    verdict="distinct",
                    because=f"reason {vid}",
                    decided_at=ts,
                )
            )

        got = await store.relation_verdicts_for(["lbl-b", "lbl-a"])
        assert [v.id for v in got] == ["v-latest", "v-frac", "v-whole", "v-earlier"]

    async def test_label_set_matching_with_duplicates_singles_and_supersets(self, store):
        t0 = datetime(2026, 6, 1, 12, 0, 0, tzinfo=UTC)
        await store.record_relation_verdict(
            RelationVerdict(
                id="v-pair",
                label_ids=["lbl-a", "lbl-b"],
                verdict="distinct",
                because="pair",
                decided_at=t0,
            )
        )
        await store.record_relation_verdict(
            RelationVerdict(
                id="v-single",
                label_ids=["lbl-a"],
                verdict="distinct",
                because="single",
                decided_at=t0 + timedelta(seconds=1),
            )
        )
        await store.record_relation_verdict(
            RelationVerdict(
                id="v-triple",
                label_ids=["lbl-a", "lbl-b", "lbl-c"],
                verdict="distinct",
                because="triple",
                decided_at=t0 + timedelta(seconds=2),
            )
        )

        assert [v.id for v in await store.relation_verdicts_for(["lbl-a", "lbl-b", "lbl-a"])] == [
            "v-pair"
        ]
        assert [v.id for v in await store.relation_verdicts_for(["lbl-a"])] == ["v-single"]
        assert [v.id for v in await store.relation_verdicts_for(["lbl-a", "lbl-a"])] == ["v-single"]
        assert [v.id for v in await store.relation_verdicts_for(["lbl-c", "lbl-a", "lbl-b"])] == [
            "v-triple"
        ]
        assert list(await store.relation_verdicts_for([])) == []
