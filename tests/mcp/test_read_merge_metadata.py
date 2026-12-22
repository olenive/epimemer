"""Read tools show the lineage of a merged fact. Its archive keeps the undo data."""

from datetime import UTC, datetime, timedelta

import pytest

from epimemer.core.types import (
    MERGE_UNDO_KEY,
    ClaimKind,
    EdgeType,
    EmbeddingRecord,
    Fact,
    NodeEdge,
    RawDocument,
    read_merge_undo,
)
from epimemer.embeddings.mock import MockEmbeddingProvider
from epimemer.mcp import tools


@pytest.fixture
async def merged_fact(storage):
    provider = MockEmbeddingProvider()
    document = RawDocument(content="The station has two platforms.", source="station guide")
    await storage.store_document(document)
    [vector] = await provider.embed([document.content])
    sources = []
    for _ in range(2):
        fact = Fact(content=document.content, source_id=document.id, claim_kind=ClaimKind.STATE)
        await storage.store_node(fact)
        await storage.store_embedding(
            EmbeddingRecord(item_id=fact.id, model_id=provider.model_id, vector=vector)
        )
        await storage.store_edge(
            NodeEdge(src_id=fact.id, dst_id=document.id, type=EdgeType.SOURCED_FROM)
        )
        sources.append(fact.id)

    merged, _ = await tools.merge_facts(sources, document.content, storage, provider)
    survivor = await storage.get_node(merged["fact_id"])
    assert read_merge_undo(survivor) is not None
    return provider, survivor, sources


async def test_read_tools_keep_lineage_and_leave_the_merge_reversible(storage, merged_fact):
    provider, survivor, sources = merged_fact
    start = survivor.created_at - timedelta(seconds=1)
    end = datetime.now(UTC) + timedelta(seconds=1)

    search, _ = await tools.search(survivor.content, storage, provider, k=1, graph_hops=0)
    found, _ = await tools.find_nodes(storage, sourced_from=survivor.source_id, limit=1)
    graph, _ = await tools.query_graph(survivor.id, storage, hops=1)
    snapshot, _ = await tools.graph_as_of(end, storage, node_types=["fact"])
    changes, _ = await tools.query_changes([(start, end)], storage, node_types=["fact"])

    for nodes in (
        search["nodes"],
        found["nodes"],
        graph["nodes"],
        snapshot["nodes"],
        changes["windows"][0]["changes"],
    ):
        [result] = [node for node in nodes if node["id"] == survivor.id]
        assert result["metadata"]["merged_from"] == sources
        assert MERGE_UNDO_KEY not in result["metadata"]

    reversal, _ = await tools.reverse_merge(survivor.id, storage)
    assert reversal["reversed"]
    assert set(reversal["restored_ids"]) == set(sources)
    # Both original edges to the same document must be back after the split.
    edges = await storage.get_edges_to(survivor.source_id, edge_type=EdgeType.SOURCED_FROM)
    assert {edge.src_id for edge in edges} == set(sources)


async def test_archiving_and_restoring_a_merge_keeps_its_undo_data(storage, merged_fact):
    provider, survivor, _ = merged_fact
    archived, _ = await tools.apply_reflection(storage, provider, archivals=[survivor.id])
    archive = archived["archive_data"]
    [exported] = archive["nodes"]
    assert exported["metadata"][MERGE_UNDO_KEY] == survivor.metadata[MERGE_UNDO_KEY]

    restored, _ = await tools.restore(storage, archive_data=archive)
    assert restored["nodes_reactivated"] == 1
    assert read_merge_undo(await storage.get_node(survivor.id)) == read_merge_undo(survivor)
