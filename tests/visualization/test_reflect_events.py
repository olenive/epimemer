"""`reflect` reports its progress to the pipeline strip.

The strip lights up for the four Petri-net pipelines, but `reflect` — the
longest-running and most interesting process in the system — is plain function
phases and never appeared. It is also the operation most worth watching: the
benchmarks put it in seconds at a thousand nodes and minutes beyond that, so a
user staring at a still strip cannot tell work from a hang.

The topology is synthetic: a linear chain named after the phases. `events.py`
does not care where a topology comes from, and the frontend renders whatever
`pipeline_started` describes.

The guarantee these pin hardest is the one `_run_net` already makes — watching
a pipeline must not change what it computes.
"""

import asyncio

import pytest

from epimemer.core.types import Fact, Topic
from epimemer.embeddings.mock import MockEmbeddingProvider
from epimemer.mcp.tools import REFLECT_PHASES, reflect
from epimemer.visualization.event_bus import create_event_bus
from epimemer.visualization.events import (
    PipelineCompleted,
    PipelineFailed,
    PipelineStarted,
    TokensUpdated,
    TransitionCompleted,
    TransitionFired,
)
from epimemer.visualization.phase_events import phase_pipeline


@pytest.fixture
def embedding_provider() -> MockEmbeddingProvider:
    return MockEmbeddingProvider(model_id="mock-embed", dimension=8)


@pytest.fixture
def bus():
    return create_event_bus()


def _recorder(bus) -> list:
    received: list = []
    bus.subscribe(handler=lambda e: received.append(e))
    return received


async def _populate(storage, embedding_provider):
    """A graph with enough in it that every phase has something to look at."""
    from epimemer.core.types import EmbeddingRecord

    for i, content in enumerate(["Cats are mammals", "Dogs are mammals", "Birds fly"]):
        topic = Topic(content=content, source_id=f"s{i}")
        fact = Fact(content=f"{content} — supporting detail", source_id=f"s{i}")
        for node in (topic, fact):
            await storage.store_node(node)
            vector = (await embedding_provider.embed([node.content]))[0]
            await storage.store_embedding(
                EmbeddingRecord(
                    item_id=node.id,
                    model_id=embedding_provider.model_id,
                    vector=vector,
                )
            )


class TestEmission:
    async def test_announces_its_topology_on_entry(self, storage, embedding_provider, bus):
        received = _recorder(bus)
        await _populate(storage, embedding_provider)

        await reflect(storage, embedding_provider, event_bus=bus)

        started = [e for e in received if isinstance(e, PipelineStarted)]
        assert len(started) == 1
        assert started[0].pipeline_name == "reflect"
        # A linear chain: one more place than transitions (the input, then one
        # output per phase), and every transition wired between its neighbours.
        assert len(started[0].place_names) == len(started[0].transition_names) + 1
        assert len(started[0].edges) == 2 * len(started[0].transition_names)

    async def test_every_phase_fires_and_completes_in_order(self, storage, embedding_provider, bus):
        received = _recorder(bus)
        await _populate(storage, embedding_provider)

        await reflect(storage, embedding_provider, event_bus=bus)

        started = next(e for e in received if isinstance(e, PipelineStarted))
        fired = [e.transition_name for e in received if isinstance(e, TransitionFired)]
        completed = [e.transition_name for e in received if isinstance(e, TransitionCompleted)]

        assert fired == list(started.transition_names)
        assert completed == fired

    async def test_ends_with_completed(self, storage, embedding_provider, bus):
        received = _recorder(bus)
        await _populate(storage, embedding_provider)

        await reflect(storage, embedding_provider, event_bus=bus)

        assert isinstance(received[-1], PipelineCompleted)
        assert received[-1].pipeline_name == "reflect"
        assert received[-1].transitions_fired == len(
            next(e for e in received if isinstance(e, PipelineStarted)).transition_names
        )
        assert received[-1].duration_ms >= 0

    async def test_phases_carry_real_durations(self, storage, embedding_provider, bus):
        received = _recorder(bus)
        await _populate(storage, embedding_provider)

        await reflect(storage, embedding_provider, event_bus=bus)

        durations = [e.duration_ms for e in received if isinstance(e, TransitionCompleted)]
        assert durations and all(d >= 0 for d in durations)

    async def test_token_counts_accumulate_across_phases(self, storage, embedding_provider, bus):
        """The strip's token badges are what make a phase's *output* visible —
        without them a run is a row of lights with no findings attached."""
        received = _recorder(bus)
        await _populate(storage, embedding_provider)

        await reflect(storage, embedding_provider, event_bus=bus)

        started = next(e for e in received if isinstance(e, PipelineStarted))
        token_events = [e for e in received if isinstance(e, TokensUpdated)]

        assert len(token_events) == len(started.transition_names)
        # Each update carries the whole run so far, not just the phase that
        # produced it, so one event read in isolation still shows the picture.
        assert [len(e.place_token_counts) for e in token_events] == list(
            range(1, len(started.transition_names) + 1)
        )
        assert set(token_events[-1].place_token_counts) == {
            f"after_{name}" for name in started.transition_names
        }

    async def test_a_failing_phase_ends_the_stream_and_re_raises(
        self, storage, embedding_provider, bus, monkeypatch
    ):
        """Without a terminal event the strip shows a pipeline that never ends."""
        received = _recorder(bus)

        async def _boom(*args, **kwargs):
            raise RuntimeError("consolidation exploded")

        monkeypatch.setattr(
            "epimemer.mcp.tools.find_similar_topic_pairs",
            _boom,
        )

        with pytest.raises(RuntimeError, match="consolidation exploded"):
            await reflect(storage, embedding_provider, event_bus=bus)

        assert isinstance(received[-1], PipelineFailed)
        assert received[-1].pipeline_name == "reflect"
        assert "consolidation exploded" in received[-1].error
        # The phase whose body raised is named, the way a net names its transition.
        assert received[-1].transition_name == "topic_consolidation"
        assert received[-1].transitions_fired == REFLECT_PHASES.index("topic_consolidation")
        assert not any(isinstance(e, PipelineCompleted) for e in received)


class TestEarlyExit:
    @pytest.mark.parametrize(
        ("only", "planned"),
        [(["temporal_contradictions"], []), (["pending_review"], ["pending_review"])],
    )
    async def test_no_phases_run(self, storage, embedding_provider, bus, only, planned):
        received = _recorder(bus)
        await reflect(storage, embedding_provider, event_bus=bus, only=only, budget_seconds=0)

        assert [type(e) for e in received] == [PipelineStarted, PipelineCompleted]
        assert received[0].transition_names == planned
        assert received[-1].transitions_fired == 0

    async def test_budget_cut_counts_only_completed_phases(self, bus):
        received = _recorder(bus)
        planned = ("pending_review", "archival_nomination", "split_detection")
        async with phase_pipeline(bus, "reflect", planned) as phase:
            await phase("pending_review", lambda: asyncio.sleep(0))
            with pytest.raises(TimeoutError):
                await asyncio.wait_for(phase("archival_nomination", asyncio.Event().wait), 0.05)

        assert [e.transition_name for e in received if isinstance(e, TransitionFired)] == [
            "pending_review",
            "archival_nomination",
        ]
        assert isinstance(received[-1], PipelineCompleted)
        assert received[-1].transitions_fired == 1
        assert not any(isinstance(e, PipelineFailed) for e in received)

    @pytest.mark.parametrize(
        "cancel_at", [PipelineStarted, TransitionFired, pytest.param(None, id="work")]
    )
    async def test_external_cancellation_closes_the_run_and_propagates(self, bus, cancel_at):
        received = _recorder(bus)
        entered = asyncio.Event()

        async def block(event=None):
            entered.set()
            await asyncio.Event().wait()

        if cancel_at is not None:
            bus.subscribe(cancel_at, handler=block)

        async def run():
            async with phase_pipeline(bus, "reflect", ("pending_review",)) as phase:
                await phase("pending_review", block)

        task = asyncio.create_task(run())
        await asyncio.wait_for(entered.wait(), 1)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

        assert isinstance(received[-1], PipelineFailed)
        assert received[-1].error
        assert received[-1].transition_name == (
            None if cancel_at is PipelineStarted else "pending_review"
        )
        assert received[-1].transitions_fired == 0
        assert not any(isinstance(e, PipelineCompleted) for e in received)

    async def test_caught_phase_timeout_is_not_blamed_for_a_later_error(self, bus):
        received = _recorder(bus)
        planned = ("pending_review", "archival_nomination")
        with pytest.raises(ValueError, match="post-phase error"):
            async with phase_pipeline(bus, "reflect", planned) as phase:
                await phase("pending_review", lambda: asyncio.sleep(0))
                with pytest.raises(TimeoutError):
                    await asyncio.wait_for(phase("archival_nomination", asyncio.Event().wait), 0.05)
                raise ValueError("post-phase error")

        assert isinstance(received[-1], PipelineFailed)
        assert received[-1].transition_name is None
        assert received[-1].transitions_fired == 1

    async def test_tokens_callback_failure_counts_the_completed_transition(self, bus):
        received = _recorder(bus)

        def bad_tokens(_result):
            raise RuntimeError("bad token count")

        with pytest.raises(RuntimeError, match="bad token count"):
            async with phase_pipeline(bus, "reflect", ("pending_review",)) as phase:
                await phase("pending_review", lambda: asyncio.sleep(0), tokens=bad_tokens)

        completed = [e for e in received if isinstance(e, TransitionCompleted)]
        assert len(completed) == 1
        assert isinstance(received[-1], PipelineFailed)
        assert received[-1].transitions_fired == 1
        assert received[-1].transition_name == "pending_review"


class TestWatchingChangesNothing:
    async def test_no_events_without_a_bus(self, storage, embedding_provider, bus):
        received = _recorder(bus)
        await _populate(storage, embedding_provider)

        await reflect(storage, embedding_provider)

        assert received == []

    async def test_the_result_is_identical_either_way(self, storage, embedding_provider, bus):
        await _populate(storage, embedding_provider)

        watched, watched_meta = await reflect(storage, embedding_provider, event_bus=bus)
        unwatched, unwatched_meta = await reflect(storage, embedding_provider)

        # `reflect` reads and proposes without writing, so two consecutive
        # calls see the same graph and must agree on every key — not merely on
        # the ones the agent acts on, as when decay made each run differ.
        assert watched == unwatched
        assert unwatched_meta.nodes_returned == watched_meta.nodes_returned
