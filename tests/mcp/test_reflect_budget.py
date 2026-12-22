import asyncio
from unittest.mock import AsyncMock

import pytest

from epimemer.embeddings.mock import MockEmbeddingProvider
from epimemer.mcp import tools
from epimemer.visualization.event_bus import create_event_bus
from epimemer.visualization.events import TransitionFired


@pytest.fixture
def provider():
    return MockEmbeddingProvider()


async def test_slow_phase_keeps_completed_lists_and_can_resume(storage, provider, monkeypatch):
    async def stalled(*args, **kwargs):
        await asyncio.sleep(10)

    with monkeypatch.context() as patch:
        patch.setattr(tools, "nominate_archival_candidates", stalled)
        result, meta = await tools.reflect(storage, provider, budget_seconds=0.25)

    assert result["partial"] is True
    assert result["pending_review"] == []
    assert result["temporal_contradictions"] == []
    assert result["cut_short"] == "archival_candidates"
    assert result["not_reached"][0] == "archival_candidates"
    assert len(result["not_reached"]) == 11
    assert result.keys().isdisjoint(result["not_reached"])
    assert "relation_pairs_suppressed" not in result
    assert "only=" in result["retry"]
    assert meta.nodes_returned == 0

    rest, _ = await tools.reflect(storage, provider, only=result["not_reached"])
    assert rest["partial"] is False
    assert rest["not_reached"] == []
    assert rest["cut_short"] is None
    assert set(result["not_reached"]) <= rest.keys()
    assert "pending_review" not in rest
    assert rest["relation_pairs_suppressed"] == 0


async def test_spent_budget_starts_nothing(storage, provider, monkeypatch):
    work = AsyncMock()
    monkeypatch.setattr(tools, "gather_pending_review", work)
    result, _ = await tools.reflect(storage, provider, budget_seconds=0, only=["pending_review"])
    work.assert_not_called()
    assert result["not_reached"] == ["pending_review"]
    assert result["cut_short"] is None
    assert "pending_review" not in result


@pytest.mark.parametrize(
    ("key", "expected"),
    [
        ("pending_review", ["pending_review"]),
        ("similar_relations", ["relation_consolidation"]),
        ("recurrences", ["contradiction_detection", "recurrence_detection"]),
    ],
)
async def test_only_runs_selected_work_and_prerequisites(storage, provider, key, expected):
    bus = create_event_bus()
    fired = []
    bus.subscribe(TransitionFired, handler=lambda event: fired.append(event.transition_name))
    result, _ = await tools.reflect(storage, provider, only=[key], event_bus=bus)
    assert fired == expected
    assert key in result
    assert result["partial"] is False
    assert "contradictions" not in result
    assert result["temporal_contradictions"] == []
    assert ("relation_pairs_suppressed" in result) == (key == "similar_relations")


async def test_invalid_selection_names_valid_lists(storage, provider):
    with pytest.raises(ValueError, match="archival_candidates"):
        await tools.reflect(storage, provider, only=["archival_nomination"])


async def test_backend_timeout_is_not_reported_as_a_partial_pass(storage, provider, monkeypatch):
    monkeypatch.setattr(tools, "gather_pending_review", AsyncMock(side_effect=TimeoutError("db")))
    with pytest.raises(TimeoutError, match="db"):
        await tools.reflect(storage, provider, budget_seconds=2)


async def test_only_missing_vectors_are_embedded_once_across_topics(storage, provider, monkeypatch):
    from epimemer.core.types import EdgeType, EmbeddingRecord, Fact, NodeEdge, Topic

    topics = [Topic(content=name) for name in ("Weather", "Climate")]
    for topic in topics:
        await storage.store_node(topic)
    for i in range(4):
        fact = Fact(content=f"Observation {i}", source_id="s1")
        await storage.store_node(fact)
        for topic in topics:
            await storage.store_edge(
                NodeEdge(src_id=fact.id, dst_id=topic.id, type=EdgeType.EXTRACTED_UNDER_TOPIC)
            )
        await storage.store_embedding(
            EmbeddingRecord(
                item_id=fact.id,
                model_id=provider.model_id if i else "another-model",
                vector=(await provider.embed([fact.content]))[0],
            )
        )
    counted = AsyncMock(wraps=provider.embed)
    monkeypatch.setattr(provider, "embed", counted)
    await tools.reflect(storage, provider, only=["split_candidates"])
    counted.assert_awaited_once_with(["Observation 0"])


async def test_reflect_reembeds_only_wrong_width_split_material(storage, provider, monkeypatch):
    from epimemer.core.types import EdgeType, EmbeddingRecord, Fact, NodeEdge, Topic

    topic = Topic(content="Mixed widths")
    await storage.store_node(topic)
    old = MockEmbeddingProvider(model_id=provider.model_id, dimension=4)
    for i in range(4):
        fact = Fact(content=f"Statement {i}", source_id="s1")
        await storage.store_node(fact)
        await storage.store_edge(
            NodeEdge(src_id=fact.id, dst_id=topic.id, type=EdgeType.TAGGED_WITH_TOPIC)
        )
        source = old if i == 0 else provider
        await storage.store_embedding(
            EmbeddingRecord(
                item_id=fact.id,
                model_id=source.model_id,
                vector=(await source.embed([fact.content]))[0],
            )
        )
    counted = AsyncMock(wraps=provider.embed)
    monkeypatch.setattr(provider, "embed", counted)

    result, _ = await tools.reflect(storage, provider, budget_seconds=24)

    assert result["partial"] is False
    assert all(key in result for _, key in tools.REFLECT_CHECKS)
    assert [row["topic_id"] for row in result["split_candidates"]] == [topic.id]
    counted.assert_awaited_once_with(["Statement 0"])


async def test_empty_pass_skips_unneeded_annotation_reads(storage, provider, monkeypatch):
    reopens = AsyncMock(return_value={})
    policy = AsyncMock()
    monkeypatch.setattr(tools, "reopen_notes", reopens)
    monkeypatch.setattr(tools, "advisory_policy", policy)
    result, _ = await tools.reflect(storage, provider, budget_seconds=0)
    assert result["partial"]
    reopens.assert_not_awaited()
    policy.assert_not_awaited()
