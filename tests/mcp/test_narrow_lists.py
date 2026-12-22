"""A discovery call that exceeds a fresh budget must have a narrower form."""

import json
from types import SimpleNamespace

import pytest

from epimemer.core.types import EdgeType, NodeEdge, RawDocument, Topic
from epimemer.mcp import server
from epimemer.mcp.retrieval_records import records_of


@pytest.mark.parametrize(
    ("tool", "key", "field"),
    [
        (server.memory_list_sources, "sources", "name"),
        (server.memory_list_relations, "relations", "label"),
    ],
)
async def test_narrow_an_oversized_list(started_deps, tool, key, field):
    started_deps["config"] = started_deps["config"].model_copy(update={"read_budget_chars": 10_000})
    storage = started_deps["storage"]
    ctx = SimpleNamespace(lifespan_context=started_deps)
    origin = Topic(content="Computing")
    await storage.store_node(origin)
    for i in range(120):
        name = f"Computing history volume {i:03}"
        if key == "sources":
            target = RawDocument(content="A chapter", source=name)
            await storage.store_document(target)
            edge = NodeEdge(src_id=origin.id, dst_id=target.id, type=EdgeType.SOURCED_FROM)
        else:
            target = Topic(content=name)
            await storage.store_node(target)
            edge = NodeEdge(src_id=origin.id, dst_id=target.id, type=EdgeType.RELATED, label=name)
        await storage.store_edge(edge)

    async def call(**kwargs):
        return json.loads(await tool(ctx, expected_graph="default", **kwargs))

    assert "refused" in (await call())["result"]
    page = await call(max_results=3, name_contains="VOLUME 11")
    assert page["result"]["truncated"] is True
    rows = page["result"][key]
    assert len(rows) == page["_meta"]["nodes_returned"] == 3
    assert all("volume 11" in row[field] for row in rows)
    if key == "sources":
        record = records_of(started_deps["retrievals"])[-1]
        assert [node.node_id for node in record.retrieved] == [row["id"] for row in rows]

    exact = (await call(max_results=1, name_contains="volume 119"))["result"]
    assert [row[field] for row in exact[key]] == ["Computing history volume 119"]
    assert not exact.get("truncated")
    assert (await call(name_contains="absent"))["result"] == {key: []}


@pytest.mark.parametrize("tool", [server.memory_list_sources, server.memory_list_relations])
@pytest.mark.parametrize("limit", [0, -1])
async def test_list_limit_must_be_positive(started_deps, tool, limit):
    ctx = SimpleNamespace(lifespan_context=started_deps)
    reply = await tool(ctx, expected_graph="default", max_results=limit)
    assert "max_results must be at least 1" in json.loads(reply)["error"]


async def test_list_sources_deterministic_ties_and_batched_lookups(storage, monkeypatch):
    from unittest.mock import AsyncMock

    from epimemer.mcp import tools

    origin = Topic(content="Origin")
    entity_b = Topic(id="entity-b", content="Publisher B")
    entity_a = Topic(id="entity-a", content="Publisher A")
    doc_b = RawDocument(id="doc-b", content="Text", source="Doc B")
    doc_a = RawDocument(id="doc-a", content="Text", source="Doc A")
    for node in (origin, entity_b, entity_a):
        await storage.store_node(node)
    for doc in (doc_b, doc_a):
        await storage.store_document(doc)
    for doc in (doc_b, doc_a):
        await storage.store_edge(
            NodeEdge(src_id=origin.id, dst_id=doc.id, type=EdgeType.SOURCED_FROM)
        )
    for entity in (entity_b, entity_a):
        await storage.store_edge(
            NodeEdge(
                src_id=origin.id,
                dst_id=entity.id,
                type=EdgeType.RELATED,
                label="published_by",
                kind="attribution",
            )
        )

    get_node_spy = AsyncMock(wraps=storage.get_node)
    get_nodes_spy = AsyncMock(wraps=storage.get_nodes)
    monkeypatch.setattr(storage, "get_node", get_node_spy)
    monkeypatch.setattr(storage, "get_nodes", get_nodes_spy)

    result, _ = await tools.list_sources(storage)
    assert [row["id"] for row in result["sources"]] == ["doc-a", "doc-b", "entity-a", "entity-b"]
    get_node_spy.assert_not_awaited()
    get_nodes_spy.assert_awaited_once_with(["entity-a", "entity-b"])


async def test_list_relations_short_circuits_empty_and_breaks_ties_deterministically(
    storage, monkeypatch
):
    from unittest.mock import AsyncMock

    from epimemer.mcp import tools

    labels_spy = AsyncMock(wraps=storage.query_relation_labels)
    verdicts_spy = AsyncMock(wraps=storage.query_relation_verdicts)
    agents_spy = AsyncMock(wraps=storage.list_agents)
    monkeypatch.setattr(storage, "query_relation_labels", labels_spy)
    monkeypatch.setattr(storage, "query_relation_verdicts", verdicts_spy)
    monkeypatch.setattr(storage, "list_agents", agents_spy)

    empty, meta = await tools.list_relations(storage)
    assert empty == {"relations": []}
    assert meta.nodes_returned == 0
    labels_spy.assert_not_awaited()
    verdicts_spy.assert_not_awaited()
    agents_spy.assert_not_awaited()

    a = Topic(content="Alpha")
    b = Topic(content="Beta")
    await storage.store_node(a)
    await storage.store_node(b)
    for label in ("zeta", "alpha", "mu"):
        await storage.store_edge(
            NodeEdge(src_id=a.id, dst_id=b.id, type=EdgeType.RELATED, label=label)
        )

    paged, _ = await tools.list_relations(storage, max_results=2)
    assert [row["label"] for row in paged["relations"]] == ["alpha", "mu"]
    assert paged["truncated"] is True
    verdicts_spy.assert_not_awaited()
    agents_spy.assert_not_awaited()
